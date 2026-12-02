"""Bounded, recoverable task engine. Model judgments remain the Router's job."""

import hashlib
import json
import os
import math
import re
from pathlib import Path
import secrets
import time
import uuid

from super_agent.herdr_adapter import AdapterError
from super_agent.native_identity import IdentityError, locate_router


GRID_LIMIT = 8


class RuntimeErrorState(ValueError):
    pass


def grid_split(layout, eligible):
    """Bisect the largest owned tile, alternating axes to form aligned rows and columns."""
    tiles = [p for p in layout["panes"] if p["pane_id"] in eligible]
    if not tiles:
        raise RuntimeErrorState("No owned task pane in this layout")
    def priority(tile):
        rect = tile["rect"]
        return rect["width"] * rect["height"], -rect["y"], -rect["x"]
    tile = max(tiles, key=priority)
    rect, area = tile["rect"], layout["area"]
    # Compare fractions of the whole tab. Allow one cell of rounding per axis.
    delta = rect["width"] * area["height"] - rect["height"] * area["width"]
    if abs(delta) <= area["width"] + area["height"]:
        horizontal = area["width"] >= 2 * area["height"]  # Terminal cells are taller than wide.
    else:
        horizontal = delta > 0
    return tile["pane_id"], "right" if horizontal else "down"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def session_id(agent):
    info = agent.get("agent_session") or {}
    if agent.get("agent") != "codex" or info.get("agent") != "codex" or info.get("kind") != "id":
        return None
    value = info.get("value")
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def snapshot_files(paths, allow_missing=False):
    if len(paths) > 64:
        raise RuntimeErrorState("Use <=64 explicit input/acceptance manifest files")
    result = []
    for name in paths:
        path = Path(name).expanduser().resolve()
        if allow_missing and not path.exists():
            result.append({"path": str(path), "sha256": None, "missing": True})
            continue
        if not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
            raise RuntimeErrorState("Input snapshots require existing files <=16 MiB; use a data/model manifest")
        result.append({"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    return sorted(result, key=lambda item: item["path"])


def overlaps(left, right):
    for a in left:
        for b in right:
            x, y = Path(a), Path(b)
            if x == y or x in y.parents or y in x.parents:
                return True
    return False


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RuntimeErrorState("Duplicate JSON key in report")
        result[key] = value
    return result


def codex_processes(info):
    result = []
    for process in info.get("foreground_processes", []):
        names = [process.get("name", ""), *process.get("argv", [])]
        if any(Path(name).name in ("codex", "codex.js") for name in names if isinstance(name, str)):
            if type(process.get("pid")) is int and process["pid"] > 0:
                result.append(process["pid"])
    return result


def parse_report(text, task):
    if not isinstance(text, str):
        raise RuntimeErrorState("Report must be text")
    begin = "SA_RESULT_BEGIN:" + task["nonce"]
    end = "SA_RESULT_END:" + task["nonce"]
    if len(text) > 1024 * 1024:
        raise RuntimeErrorState("Report missing, truncated, oversized, or ambiguous")
    marker_pattern = r"(?m)^[ \t]*(?:[•›│][ \t]+)?(?P<marker>" + re.escape(begin) + "|" + re.escape(end) + r")[ \t]*$"
    markers = list(re.finditer(marker_pattern, text))
    if not markers or len(markers) % 2:
        raise RuntimeErrorState("Incomplete report markers")
    candidates = []
    for i in range(0, len(markers), 2):
        first, last = markers[i:i + 2]
        if first.group("marker") != begin or last.group("marker") != end:
            raise RuntimeErrorState("Nested or out-of-order report markers")
        body = text[first.end():last.start()].strip()
        fenced = re.fullmatch(r"```(?:json)?[ \t]*\n(.*?)\n```", body, re.S | re.I)
        if fenced:
            body = fenced.group(1).strip()
        result = json.loads(body, object_pairs_hook=strict_object,
                            parse_constant=lambda value: (_ for _ in ()).throw(RuntimeErrorState("Non-finite JSON")))
        # Herdr's terminal snapshot may include the original user assignment.
        # Ignore only our exact invalid-placeholder schema, not arbitrary bad
        # reports or a second valid result.
        if isinstance(result, dict) and result.get("status") == "<complete>" and result.get("verdict") == "<PASS|FAIL|NEEDS_EVIDENCE>" and result.get("summary") == "<your conclusion>" and result.get("task_id") == task["id"] and result.get("nonce") == task["nonce"]:
            continue
        candidates.append(result)
    if len(candidates) != 1:
        raise RuntimeErrorState("Missing or ambiguous final report")
    result = candidates[0]
    if not isinstance(result, dict):
        raise RuntimeErrorState("Report must be an object")
    expected = {"schema_version": 1, "task_id": task["id"], "nonce": task["nonce"],
                "status": "complete", "source_revision": task["source_revision"]}
    if any(result.get(key) != value for key, value in expected.items()):
        raise RuntimeErrorState("Report identity, completion, or source revision mismatch")
    if result.get("verdict") not in ("PASS", "FAIL", "NEEDS_EVIDENCE"):
        raise RuntimeErrorState("Invalid report verdict")
    if not isinstance(result.get("summary"), str) or not result["summary"].strip():
        raise RuntimeErrorState("Empty report summary")
    for key in ("findings", "evidence", "background_jobs"):
        if not isinstance(result.get(key), list):
            raise RuntimeErrorState("Missing report list: " + key)
    return result


class Runtime:
    def __init__(self, store, herdr, codex=None, clock=time.time, *, report_reader=None):
        self.dispatch_token = None
        self.router_backend = None
        self.store, self.herdr, self.codex, self.clock = store, herdr, codex, clock
        self.report_reader = report_reader

    def _event(self, state, kind, task_id=None, **payload):
        state["events"].append({"seq": len(state["events"]) + 1, "at": self.clock(),
                                "kind": kind, "task_id": task_id, **payload})

    def _update(self, task_id, **fields):
        with self.store.transaction() as state:
            state["tasks"][task_id].update(fields)

    def _task(self, task_id):
        try:
            return self.store.snapshot()["tasks"][task_id]
        except KeyError:
            raise RuntimeErrorState("Unknown task") from None

    def _binding(self):
        self.herdr.ensure_context()
        state = self.store.snapshot()
        binding = state.get("binding")
        if not binding or self.herdr.instance_id() != binding["instance_id"]:
            raise RuntimeErrorState("Missing or changed Herdr instance binding")
        home = str(Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser().resolve())
        if binding.get("codex_home", home) != home:
            raise RuntimeErrorState("Codex backend home changed; refusing cross-backend actions")
        try:
            agent, identity = locate_router(self.herdr, binding["thread_id"], binding.get("native_origin"))
        except IdentityError as error:
            raise RuntimeErrorState(str(error)) from error
        if not binding.get("native_origin") and identity.get("native_origin"):
            raise RuntimeErrorState("Hook-bound ledger lost Session metadata; explicitly rebind to pin native proof. Read-only checks never change binding authority.")
        if any(agent.get(k) != binding[k] for k in ("workspace_id", "tab_id", "pane_id")):
            raise RuntimeErrorState("Router conversation is missing, moved, or ambiguous; rebind explicitly")
        return binding

    def authorize(self, caller_thread_id, operation, task_id=None):
        binding = self._binding()
        if caller_thread_id == binding["thread_id"]:
            return
        if operation == "report" and task_id:
            task = self._task(task_id)
            if caller_thread_id == task.get("session_id"):
                return
        raise RuntimeErrorState("Caller does not own this runtime operation")

    @staticmethod
    def _validate_goal(goal, criteria):
        if not isinstance(goal, str) or not goal.strip() or not isinstance(criteria, list) or not criteria:
            raise RuntimeErrorState("Original goal and acceptance criteria are required")
        if any(not isinstance(c, dict) or not isinstance(c.get("id"), str) or not c["id"].strip() or not isinstance(c.get("description"), str) or not c["description"].strip() for c in criteria):
            raise RuntimeErrorState("Criteria need nonempty string IDs and descriptions")
        ids = [c["id"] for c in criteria]
        if len(set(ids)) != len(ids) or any(not c.get("description") for c in criteria):
            raise RuntimeErrorState("Criteria need unique IDs and descriptions")

    def begin(self, objective, criteria):
        """Set the original goal once the user is ready to delegate from chat."""
        self._binding()
        self._validate_goal(objective, criteria)
        with self.store.transaction() as state:
            goal = state["goal"]
            if state["paused"] or state["stopped"]:
                raise RuntimeErrorState("Runtime paused or stopped")
            if goal["state"] == "awaiting_goal":
                goal.update(objective=objective, criteria=criteria, state="active")
                self._event(state, "goal.started")
            elif goal["state"] != "active" or goal["objective"] != objective or goal["criteria"] != criteria:
                raise RuntimeErrorState("Cannot replace the original goal")
            return goal

    def bind(self, thread_id, cwd, goal, criteria, limits=None, native_origin=None, *, chat=False):
        self.herdr.ensure_context()
        thread_id = str(uuid.UUID(thread_id))
        cwd = str(Path(cwd).resolve())
        if chat:
            if goal is not None or criteria != []:
                raise RuntimeErrorState("An empty chat must start without an objective or criteria")
        else:
            self._validate_goal(goal, criteria)
        try:
            agent, identity = locate_router(self.herdr, thread_id, native_origin)
            from super_agent.foreground import verify_pair_message
            verify_pair_message(self.herdr, agent["pane_id"], identity)
        except IdentityError as error:
            raise RuntimeErrorState(str(error)) from error
        if str(Path(agent.get("cwd", "")).resolve()) != cwd:
            raise RuntimeErrorState("Router cwd differs from the requested project")
        binding = {"thread_id": thread_id, "instance_id": self.herdr.instance_id(),
                   "pane_id": agent["pane_id"], "tab_id": agent["tab_id"],
                   "workspace_id": agent["workspace_id"], "cwd": cwd,
                   "codex_home": str(Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser().resolve()),
                   **identity}
        defaults = {"max_workers": GRID_LIMIT, "max_agents": GRID_LIMIT, "max_review_rounds": 3,
                    "max_tasks": 64,
                    "task_timeout": 900, "wall_seconds": 3600,
                    "watchdog_interval": 300, "max_watchdogs": 3,
                    "auto_notify": False, "archive_backend": "cli", "codex_command": None,
                    "codex_url": None}
        if limits is not None and (not isinstance(limits, dict) or set(limits) - set(defaults)):
            raise RuntimeErrorState("Unknown or invalid runtime limit fields")
        existing_limits = self.store.snapshot().get("limits", {})
        defaults.update(existing_limits)
        defaults.update(limits or {})
        for key in ("max_workers", "max_agents", "max_review_rounds", "max_tasks", "task_timeout", "wall_seconds"):
            if isinstance(defaults[key], bool) or not isinstance(defaults[key], (int, float)) or not math.isfinite(defaults[key]) or defaults[key] <= 0:
                raise RuntimeErrorState("Invalid positive limit: " + key)
        for key in ("watchdog_interval", "max_watchdogs"):
            if isinstance(defaults[key], bool) or not isinstance(defaults[key], (int, float)) or not math.isfinite(defaults[key]) or defaults[key] < 0:
                raise RuntimeErrorState("Invalid nonnegative limit: " + key)
        for key in ("max_workers", "max_agents", "max_review_rounds", "max_watchdogs", "max_tasks"):
            if not isinstance(defaults[key], int):
                raise RuntimeErrorState("Concurrency/count limits must be integers")
        if not existing_limits and "max_workers" not in (limits or {}):
            defaults["max_workers"] = min(GRID_LIMIT, defaults["max_agents"])
        if defaults["max_workers"] > defaults["max_agents"]:
            raise RuntimeErrorState("max_workers cannot exceed max_agents")
        if defaults["archive_backend"] not in ("cli", "api"):
            raise RuntimeErrorState("Invalid archive backend")
        command = defaults["codex_command"]
        if command is not None and (not isinstance(command, list) or not command or any(not isinstance(x, str) or not x or "\0" in x for x in command)):
            raise RuntimeErrorState("codex_command must be an explicit argv array, not shell text")
        if defaults["codex_url"] is not None and (not isinstance(defaults["codex_url"], str) or not defaults["codex_url"].strip()):
            raise RuntimeErrorState("codex_url must be an explicit supported WebSocket endpoint")
        if defaults["codex_url"] and command:
            raise RuntimeErrorState("Choose codex_url or codex_command, not both")
        if not isinstance(defaults["auto_notify"], bool):
            raise RuntimeErrorState("auto_notify must be boolean")
        with self.store.transaction() as state:
            old = state.get("binding")
            if old and (old["thread_id"] != thread_id or old["cwd"] != cwd):
                raise RuntimeErrorState("Cannot take over another Router's ledger")
            if old and old["instance_id"] != binding["instance_id"] and any(t.get("pane_id") and t["close"] != "confirmed" for t in state["tasks"].values()):
                raise RuntimeErrorState("Herdr instance changed with live/unresolved resources; never reuse old Pane IDs")
            if state.get("goal") and (state["goal"]["objective"] != goal or state["goal"]["criteria"] != criteria):
                raise RuntimeErrorState("Cannot silently replace original goal/criteria")
            state["binding"] = binding
            if state["created_at"] is None:
                state["created_at"] = self.clock()
                state["limits"] = defaults
                state["goal"] = {"objective": goal, "criteria": criteria,
                                 "state": "awaiting_goal" if chat else "active"}
                # No implicit one-hour expiry. An explicit wall_seconds in the
                # goal remains a bounded choice; legacy ledgers are unchanged.
                state["scheduling_policy"] = {
                    "wall_mode": "bounded" if limits and "wall_seconds" in limits else "router_controlled",
                    "task_mode": "bounded" if limits and "max_tasks" in limits else "router_controlled"}
            elif limits:
                mutable = {"codex_url", "codex_command", "archive_backend", "auto_notify"}
                for key, value in limits.items():
                    if key not in mutable and value != state["limits"].get(key):
                        raise RuntimeErrorState("Rebind cannot widen/reset the original execution limits")
                for key in mutable:
                    state["limits"][key] = defaults[key]
            self._event(state, "runtime.bound")
        return binding

    def enqueue(self, role, prompt, request_id, dependencies=None, parent_task=None,
                write_paths=None, input_files=None, resources=None, timeout=None, beside_router=None):
        binding = self._binding()
        if role not in ("worker", "reviewer", "watchdog") or not isinstance(prompt, str) or not prompt.strip() or not isinstance(request_id, str) or not request_id:
            raise RuntimeErrorState("Invalid role, prompt, or request ID")
        if role != "worker" and (write_paths or resources):
            raise RuntimeErrorState("Read-only agents cannot reserve write paths or compute resources")
        payload = {"role": role, "prompt": prompt, "dependencies": dependencies or [],
                   "parent_task": parent_task, "write_paths": sorted(str(Path(p).resolve()) for p in (write_paths or [])),
                   "input_files": sorted(str(Path(p).resolve()) for p in (input_files or [])),
                   "resources": sorted(resources or []), "timeout": timeout}
        if beside_router is not None and (type(beside_router) is not bool or (beside_router and role == "watchdog")):
            raise RuntimeErrorState("Only a Worker or Reviewer can request a Pane beside the Router")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0):
            raise RuntimeErrorState("Task timeout must be positive")
        with self.store.transaction() as state:
            previous = next((t for t in state["tasks"].values() if t["request_id"] == request_id), None)
            layout = "tab" if beside_router is False else "task_grid"
            if previous and beside_router is None:
                layout = previous["layout"]
            if previous and previous["layout"] == "router_right" and beside_router is True:
                layout = "router_right"
            if layout == "task_grid":
                payload["layout"] = layout
            elif layout == "router_right":
                payload["beside_router"] = True  # 0.1.1 request fingerprint
            fingerprint = digest(payload)
            if previous:
                if previous["request_digest"] != fingerprint:
                    raise RuntimeErrorState("Request ID reused with different input")
                return previous
            if state["paused"] or state["stopped"] or state["goal"]["state"] != "active":
                raise RuntimeErrorState("Runtime paused, stopped, or goal ended")
            if self._task_budget_exhausted(state):
                raise RuntimeErrorState("Total task creation budget exhausted")
            if role == "watchdog" and sum(t["role"] == "watchdog" for t in state["tasks"].values()) >= state["limits"]["max_watchdogs"]:
                raise RuntimeErrorState("Watchdog creation budget exhausted")
            for dep in payload["dependencies"]:
                if dep not in state["tasks"]:
                    raise RuntimeErrorState("Unknown dependency")
            if parent_task and (parent_task not in state["tasks"] or state["tasks"][parent_task]["role"] != "worker"):
                raise RuntimeErrorState("Reviewer parent must be a registered Worker")
            if role == "reviewer":
                rounds = sum(t["role"] == "reviewer" and t.get("parent_task") == parent_task for t in state["tasks"].values())
                if rounds >= state["limits"]["max_review_rounds"]:
                    raise RuntimeErrorState("Review round budget exhausted")
            files = snapshot_files(payload["input_files"])
            task_id = str(uuid.uuid4())
            task = {**payload, "id": task_id, "request_id": request_id, "request_digest": fingerprint,
                    "nonce": secrets.token_hex(16), "name": "sa_" + role[0] + "_" + uuid.UUID(task_id).hex[:20],
                    "state": "queued", "created_at": self.clock(), "owned": True,
                    "source_files": files, "source_revision": digest(files),
                    "deadline": self.clock() + (timeout or state["limits"]["task_timeout"]),
                    "pane_id": None, "tab_id": None, "session_id": None,
                    "layout": layout,
                    "launch": "pending", "delivery": "pending", "report": None,
                    "exit": "pending", "archive": "pending", "close": "pending", "errors": []}
            state["tasks"][task_id] = task
            self._event(state, "task.queued", task_id, role=role)
            return task

    def _error(self, task_id, phase, error, uncertain=False):
        with self.store.transaction() as state:
            task = state["tasks"][task_id]
            item = {"at": self.clock(), "phase": phase, "message": str(error),
                    "details": str(getattr(error, "details", ""))[:16000], "uncertain": bool(uncertain)}
            if task["errors"] and all(task["errors"][-1].get(k) == item[k] for k in ("phase", "message")):
                return
            task["errors"].append(item)
            if phase in ("launch", "delivery"):
                task[phase] = "uncertain" if uncertain else "failed"
                task["state"] = "uncertain" if uncertain else "blocked"
            self._event(state, "task.problem", task_id, phase=phase, message=str(error))

    def _live_agent(self, task):
        agent = self.herdr.get_agent(task["name"])
        if agent.get("pane_id") != task["pane_id"]:
            raise RuntimeErrorState("Agent moved or name now identifies a different Pane")
        if agent.get("tab_id") != task["tab_id"]:
            raise RuntimeErrorState("Agent moved to a different Tab")
        sid = session_id(agent)
        if task.get("session_id") and sid != task["session_id"]:
            raise RuntimeErrorState("Reviewer/Worker Session identity changed")
        return agent

    def _codex_input_ready(self, name):
        # A trust/approval menu also uses a `›` selection cursor and may be
        # misclassified idle by Herdr. Only the latest normal empty input
        # prompt permits terminal submission; unknown/localized UI fails closed.
        lines = re.findall(r"(?m)^\s*›[^\n]*$", self.herdr.read(name, 80, visible=True))
        return bool(lines and re.fullmatch(r"\s*›\s*Ask Codex to do anything(?:…|\.\.\.)?\s*", lines[-1]))

    @staticmethod
    def _grid_occupant_matches(task, agent):
        if agent is None:
            return task["launch"] == "pane_created" or task["exit"] == "confirmed"
        return (agent.get("name") == task["name"]
                and (not task["session_id"] or session_id(agent) == task["session_id"]))

    def _create_pane(self, task_id, binding):
        # Serialize the slot reservation, including when two standalone ticks race.
        workspace = binding["workspace_id"]
        target = None
        direction = "right"
        title = None
        with self.store.transaction() as state:
            task = state["tasks"][task_id]
            if task["launch"] != "pending" or not self._available(state, task):
                return False
            panes = self.herdr.panes(workspace)
            before_panes = [p["pane_id"] for p in panes]
            before_tabs = [t["tab_id"] for t in self.herdr.tabs(workspace)]
            split_tab = None
            if task["layout"] == "task_grid":
                members = {t["pane_id"]: t for t in state["tasks"].values()
                           if t["layout"] == "task_grid" and t["pane_id"] and t["close"] != "confirmed"}
                if members:
                    tab_ids = {t["tab_id"] for t in members.values()}
                    if len(tab_ids) != 1 or binding["tab_id"] in tab_ids:
                        raise RuntimeErrorState("Task grid no longer has a distinct task tab")
                    split_tab = tab_ids.pop()
                    eligible = {p["pane_id"] for p in panes if p["tab_id"] == split_tab} & members.keys()
                    if not eligible:
                        raise RuntimeErrorState("Cannot locate an owned pane in the task tab")
                    agents = {a["pane_id"]: a for a in self.herdr.agents()}
                    eligible = {pid for pid in eligible
                                if self._grid_occupant_matches(members[pid], agents.get(pid))}
                    if not eligible:
                        raise RuntimeErrorState("No task pane has its original occupant")
                    layout = self.herdr.pane_layout(min(eligible))
                    if layout["tab_id"] != split_tab or layout["workspace_id"] != workspace:
                        raise RuntimeErrorState("Task pane moved during layout inspection")
                    if len(layout["panes"]) >= GRID_LIMIT:
                        return False
                    target, direction = grid_split(layout, eligible)
                else:
                    title = "Tasks-" + binding["thread_id"][:8]
            elif task["layout"] == "router_right":
                target, split_tab = binding["pane_id"], binding["tab_id"]
            elif task["layout"] == "right":
                parent = state["tasks"][task["parent_task"]]
                if parent["close"] == "confirmed":
                    task["layout"] = "tab"
                else:
                    self._live_agent(parent)
                    if parent["pane_id"] == binding["pane_id"]:
                        raise RuntimeErrorState("Never split the Router Pane")
                    target, split_tab = parent["pane_id"], parent["tab_id"]
            task.update(launch="intent", before_tabs=before_tabs, before_panes=before_panes,
                        split_tab=split_tab, tab_label=title or task["name"])
        if target is None:
            result = self.herdr.create_tab(workspace, binding["cwd"], task["name"], title=title)
        elif task["layout"] == "task_grid":
            result = self.herdr.split_pane(target, binding["cwd"], direction, task["name"])
        else:
            result = self.herdr.split_right(target, binding["cwd"], label=task["name"])
        valid_tab = result["tab_id"] == split_tab if split_tab else result["tab_id"] not in before_tabs
        if not valid_tab or result["pane_id"] == binding["pane_id"] or result["pane_id"] in before_panes:
            raise AdapterError("Creation receipt does not identify the requested new Pane", uncertain=True)
        self._update(task_id, pane_id=result["pane_id"], tab_id=result["tab_id"], launch="pane_created")
        return True

    def _launch(self, task_id):
        binding = self._binding()
        task = self._task(task_id)
        if task["launch"] not in ("pending", "pane_created", "session_pending"):
            return
        if self.clock() < task.get("next_launch_at", 0):
            return
        try:
            if not task["pane_id"]:
                if not self._create_pane(task_id, binding):
                    return
                task = self._task(task_id)
            if task["launch"] == "pane_created":
                # A creation receipt does not mean an interactive shell has
                # finished its startup commands. Wait without blocking Router.
                info = self.herdr.process_info(task["pane_id"])
                if (not info.get("shell_pid") or
                        info.get("foreground_process_group_id") != info["shell_pid"]):
                    self._update(task_id, next_launch_at=self.clock() + 2)
                    return
                self._update(task_id, launch="start_intent")
                self.herdr.start_agent(task["name"], task["pane_id"], task["role"])
                self._update(task_id, launch="session_pending")
                task = self._task(task_id)
            agent = self._live_agent(task)
            sid = session_id(agent)
            info = self.herdr.process_info(task["pane_id"])
            pids = codex_processes(info)
            if not pids or info.get("foreground_process_group_id") == info.get("shell_pid"):
                raise RuntimeErrorState("Registered Agent is not a confirmed foreground Codex process")
            if task.get("agent_pids") and not set(task["agent_pids"]) & set(pids):
                raise RuntimeErrorState("Foreground Agent changed before identity was confirmed")
            self._update(task_id, agent_pids=pids, shell_pid=info["shell_pid"])
            if not sid:
                # Some clients create/report the UUID only on their first turn.
                # Never send actual work yet: issue at most one inert identity
                # handshake to this newly owned, foreground-verified process.
                if task.get("identity_probe") is None and agent.get("agent_status") in ("idle", "done"):
                    # Some Herdr versions classify the Codex startup/splash as
                    # idle. Never paste even the inert handshake until an actual
                    # Codex input prompt is visible. Unknown UI stays pending.
                    if not self._codex_input_ready(task["name"]):
                        self._update(task_id, next_launch_at=self.clock() + 2)
                        return
                    self._update(task_id, identity_probe="intent")
                    self.herdr.prompt(task["name"], "Session identity handshake only. Reply exactly SUPER_AGENT_READY " + task["nonce"] + ". Do not use tools, modify files, delegate or start work. Actual authorized work arrives only after your Session UUID is confirmed.")
                    self._update(task_id, identity_probe="sent")
                return
            if sid == binding["thread_id"]:
                raise RuntimeErrorState("New Agent shares the Router's Session")
            self._update(task_id, session_id=sid, agent_pids=pids, shell_pid=info["shell_pid"], launch="confirmed", state="ready")
            self._submit(task_id)
        except (AdapterError, RuntimeErrorState, KeyError) as error:
            if (isinstance(error, AdapterError) and error.code == "agent_pane_busy"
                    and not error.uncertain and self._task(task_id)["launch"] == "start_intent"):
                self._update(task_id, launch="pane_created", next_launch_at=self.clock() + 2)
                return
            self._error(task_id, "launch", error, getattr(error, "uncertain", False))

    def _assignment(self, task):
        result_spec = {"schema_version": 1, "task_id": task["id"], "nonce": task["nonce"],
                       "status": "<complete>", "verdict": "<PASS|FAIL|NEEDS_EVIDENCE>",
                       "summary": "<your conclusion>", "findings": [], "evidence": [],
                       "background_jobs": [], "source_revision": task["source_revision"], "input_nonces": []}
        return (
            "You are the " + task["role"] + " for this authorized task. Do not delegate, manage other Sessions, "
            "change the goal, or exceed declared resources. Reviewer/watchdog are read-only; no training or batch inference. "
            "Do not exit, archive, or close your own Pane. The Router owns lifecycle and final acceptance.\n"
            "Declared write paths: " + json.dumps(task["write_paths"]) + "\n"
            "Declared resources: " + json.dumps(task["resources"]) + "\n"
            "Scheduling deadline: " + str(task["deadline"]) + "; remaining seconds: " + str(max(0, task["deadline"] - self.clock())) + ". Finish/report within the authorized budget; do not kill or restart existing experiments.\n"
            "Inputs/version: " + json.dumps(task["source_files"]) + "\n"
            "Original goal: " + json.dumps(self.store.snapshot()["goal"], ensure_ascii=False) + "\n"
            "TASK:\n" + task["prompt"] + "\n"
            "When actually finished, output exactly ONE final report block (the values below are a schema template, not facts):\n"
            "SA_RESULT_BEGIN:" + task["nonce"] + "\n" + json.dumps(result_spec, ensure_ascii=False) +
            "\nSA_RESULT_END:" + task["nonce"] + "\n"
            "Only use status=complete after the work is finished. In background_jobs, truthfully list surviving jobs "
            "launched/owned by this task; observed Router infrastructure or other tasks belong in evidence, not in your job list. "
            "A report PASS is not final goal acceptance. Stop at the input prompt after reporting."
        )

    def _submit(self, task_id):
        task = self._task(task_id)
        if task["delivery"] != "pending" or not task["session_id"]:
            return
        try:
            agent = self._live_agent(task)
            if agent.get("agent_status") not in ("idle", "done"):
                return
            info = self.herdr.process_info(task["pane_id"])
            if info.get("foreground_process_group_id") == info.get("shell_pid") or not set(codex_processes(info)) & set(task.get("agent_pids", [])):
                raise RuntimeErrorState("Owned Agent is not in foreground; never paste task text into another program")
            if not self._codex_input_ready(task["name"]):
                return  # No task text or Enter may answer an unknown UI dialog.
            self._update(task_id, delivery="intent")
            self.herdr.prompt(task["name"], self._assignment(task))
            self._update(task_id, delivery="sent", state="submitted")
        except (AdapterError, RuntimeErrorState) as error:
            self._error(task_id, "delivery", error, getattr(error, "uncertain", False))

    def _available(self, state, candidate):
        active = [t for t in state["tasks"].values()
                  if t["close"] != "confirmed" and (t["pane_id"] or t["launch"] in ("intent", "uncertain"))]
        if candidate["layout"] == "task_grid" and any(
                t["layout"] == "task_grid" and not t["pane_id"] for t in active):
            return False  # Reconcile an outstanding creation before choosing another grid slot.
        if len(active) >= state["limits"]["max_agents"]:
            return False
        if candidate["role"] == "worker" and sum(t["role"] == "worker" for t in active) >= state["limits"]["max_workers"]:
            return False
        if any(overlaps(candidate["write_paths"], t["write_paths"]) or set(candidate["resources"]) & set(t["resources"]) for t in active):
            return False
        return all(state["tasks"][dep]["state"] == "accepted" for dep in candidate["dependencies"])

    def tick(self):
        state = self.store.snapshot()
        if self.router_backend:
            self.router_backend.notifications()  # Wake receipts use RPC replies, not streamed tokens.
            if not state["tasks"]:
                return {"status": "idle"}
        if (state.get("goal") or {}).get("state") == "awaiting_goal":
            return {"status": "inactive"}
        self._binding()
        if self.codex:
            owned = {t.get("session_id"): t["id"] for t in state["tasks"].values() if t.get("session_id")}
            for message in getattr(self.codex, "notifications", lambda: [])():
                if not isinstance(message, dict) or not isinstance(message.get("params"), dict):
                    continue
                params = message["params"]
                sid = params.get("threadId")
                if not isinstance(sid, str):
                    continue
                if sid not in owned and sid != state["binding"]["thread_id"]:
                    continue  # Never ingest unrelated conversations.
                if "id" in message and "method" in message:
                    with self.store.transaction() as current:
                        self._event(current, "codex.action_required", owned.get(sid), method=message["method"], request_id=message["id"], note="No automatic approval response")
                elif message.get("method") == "turn/completed" and sid in owned:
                    self._update(owned[sid], next_observe=0)
        if state["paused"] or state["stopped"] or state["goal"]["state"] != "active":
            return {"status": "inactive"}
        if self._wall_mode(state) == "bounded" and self.clock() >= state["created_at"] + state["limits"]["wall_seconds"]:
            with self.store.transaction() as current:
                current["paused"] = True
                self._event(current, "budget.expired", action="paused_without_killing_processes")
            return {"status": "budget_expired"}
        for task in list(state["tasks"].values()):
            if self.clock() >= task["deadline"] and task["state"] not in ("accepted", "rejected", "delivered", "needs_fix"):
                if task["state"] != "expired":
                    self._update(task["id"], state="expired")
                    with self.store.transaction() as current:
                        self._event(current, "task.expired", task["id"], action="no_forced_kill")
                continue
            if task["state"] == "queued" and self._available(self.store.snapshot(), task):
                self._launch(task["id"])
            elif task["launch"] in ("session_pending", "pane_created"):
                self._launch(task["id"])
            elif task["launch"] == "confirmed" and task["delivery"] == "pending":
                self._submit(task["id"])
            elif task["delivery"] == "sent" and task["report"] is None and self.clock() >= task.get("next_observe", 0):
                try:
                    agent = self._live_agent(task)
                    if agent.get("agent_status") == "working":
                        self._update(task["id"], state="running")
                    elif agent.get("agent_status") in ("idle", "done"):
                        self.collect(task["id"])
                except (AdapterError, RuntimeErrorState) as error:
                    self._error(task["id"], "observe", error)
                self._update(task["id"], next_observe=self.clock() + 10)
            task = self._task(task["id"])
            if task.get("cleanup_requested") and task["close"] != "confirmed" and self.clock() >= task.get("next_cleanup", 0):
                self.cleanup(task["id"], confirm_no_background=True, _automatic=True)
                self._update(task["id"], next_cleanup=self.clock() + 5)
            elif task["role"] in ("reviewer", "watchdog") and task["report"] and task.get("report_consumed") and (task["close"] != "confirmed" or task["archive"] not in ("confirmed", "uncertain")) and self.clock() >= task.get("next_cleanup", 0):
                self.cleanup(task["id"], _automatic=True)
                self._update(task["id"], next_cleanup=self.clock() + 30)
        self._watchdog()
        if self.router_backend or state["limits"].get("auto_notify"):
            self.deliver_events()
        return {"status": "processed", "pending_events": len(self.events(self.store.snapshot()["acked_seq"]))}

    def _completed_text(self, task):
        if self.codex:
            try:
                thread = self.codex.read_thread(task["session_id"])
                for turn in reversed(thread.get("turns", [])):
                    if turn.get("status") != "completed":
                        continue
                    parts = [item.get("text", "") for item in turn.get("items", []) if item.get("type") == "agentMessage"]
                    text = "\n".join(parts)
                    if "SA_RESULT_BEGIN:" + task["nonce"] in text:
                        return text
            except AdapterError:
                pass  # Explicit terminal fallback; never wake/resume a Session here.
        return self.herdr.read(task["name"], lines=400)

    @staticmethod
    def _verify_append_only_snapshot(original, snapshot_path, current):
        snapshot = snapshot_files([snapshot_path])[0]
        if snapshot["sha256"] != original["sha256"]:
            raise RuntimeErrorState("Historical snapshot does not match original declared bytes")
        def read_object(path):
            value = json.loads(Path(path).read_text(), object_pairs_hook=strict_object,
                               parse_constant=lambda _: (_ for _ in ()).throw(RuntimeErrorState("Nonfinite input JSON")))
            if not isinstance(value, dict):
                raise RuntimeErrorState("Append-only reconciliation requires JSON objects")
            return value
        before, after = read_object(snapshot["path"]), read_object(current["path"])
        if not all(key in after and digest(value) == digest(after[key])
                   for key, value in before.items()):
            raise RuntimeErrorState("Original input facts changed; not an append-only update")
        return snapshot

    def reconcile_input_snapshot(self, task_id, input_path, snapshot_path, reason):
        """Router attests exact historical bytes after top-level JSON additions.

        Does not change source_files/revision, scope, clocks, budgets or report.
        Reconciliation is invalidated by any later current/snapshot byte change.
        """
        binding = self._binding()
        task = self._task(task_id)
        if task["role"] != "worker" or task.get("report") or not task["owned"]:
            raise RuntimeErrorState("Only an owned uncollected Worker input can be reconciled")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise RuntimeErrorState("Historical reconciliation requires a bounded reason")
        source = str(Path(input_path).resolve())
        original = next((f for f in task["source_files"] if f["path"] == source), None)
        if original is None:
            raise RuntimeErrorState("Input was not declared for this task")
        saved = Path(snapshot_path).resolve()
        if not any(saved == Path(p) or Path(p) in saved.parents for p in task["write_paths"]):
            raise RuntimeErrorState("Snapshot must belong to the original Worker write scope")
        current = snapshot_files([source])[0]
        snapshot = self._verify_append_only_snapshot(original, str(saved), current)
        resolution = {"original": original, "snapshot": snapshot, "current": current,
                      "router_thread_id": binding["thread_id"], "reason": reason.strip()}
        with self.store.transaction() as state:
            state["tasks"][task_id].setdefault("input_snapshot_resolutions", {})[source] = resolution
            self._event(state, "task.input_snapshot_reconciled", task_id, **resolution)
        return {"status": "historical_input_reconciled", "task_id": task_id,
                "resolution": resolution, "task_deadline_unchanged": task["deadline"]}

    def collect(self, task_id, report_text=None):
        self._binding()
        task = self._task(task_id)
        if task["report"] is not None:
            return task
        if not task["session_id"]:
            raise RuntimeErrorState("Session identity is not confirmed")
        agent = self._live_agent(task)
        if agent.get("agent_status") not in ("idle", "done"):
            return {"status": "still_working"}
        try:
            text = report_text if report_text is not None else task.get("candidate_report") or self._completed_text(task)
            source = "submitted" if report_text is not None or task.get("candidate_report") else "session"
            try:
                report = parse_report(text, task)
            except ValueError:
                if source == "submitted" or self.report_reader is None:
                    raise
                # A narrow rendered pane may insert hard newlines into JSON strings.
                # Read the same live session's final assistant message, byte for byte.
                text = self.report_reader(task["session_id"])
                report = parse_report(text, task)
                source = "thread/read"
            inputs = [e for e in self.store.snapshot()["effects"].values() if e.get("kind") == "worker_input" and e["task_id"] == task_id and e["state"] in ("sent", "intent", "uncertain")]
            acknowledged = report.get("input_nonces", [])
            if not isinstance(acknowledged, list) or any(e["nonce"] not in acknowledged for e in inputs):
                raise RuntimeErrorState("Worker report did not acknowledge all delivered/uncertain inputs")
            delivered_files = snapshot_files([f["path"] for f in task["source_files"]], allow_missing=task["role"] == "worker")
            for before, after in zip(task["source_files"], delivered_files):
                allowed_write = any(Path(before["path"]) == Path(p) or Path(p) in Path(before["path"]).parents for p in task["write_paths"])
                if before != after and (task["role"] != "worker" or not allowed_write):
                    resolution = task.get("input_snapshot_resolutions", {}).get(before["path"])
                    if (task["role"] != "worker" or not resolution or
                            resolution["original"] != before or resolution["current"] != after):
                        raise RuntimeErrorState("Undeclared input changed during work/review; original report is stale")
                    saved = self._verify_append_only_snapshot(before, resolution["snapshot"]["path"], after)
                    if saved != resolution["snapshot"]:
                        raise RuntimeErrorState("Historical snapshot changed after Router reconciliation")
            path = self.store.save_report(task_id, text)
            with self.store.transaction() as state:
                state["tasks"][task_id].update(report=report, report_source=source, report_path=path, report_sha256=hashlib.sha256(text.encode()).hexdigest(), report_consumed=False, state="delivered", delivered_files=delivered_files, output_revision=digest(delivered_files))
                for effect in state["effects"].values():
                    if effect.get("kind") == "worker_input" and effect["task_id"] == task_id and effect["nonce"] in acknowledged:
                        effect["state"] = "acknowledged"
                self._event(state, "task.delivered", task_id, verdict=report["verdict"], report_path=path)
            return self._task(task_id)
        except (AdapterError, ValueError, KeyError, OSError) as error:
            if getattr(error, "code", None) in ("turn_pending", "agent_not_idle"):
                return {"status": "still_working"}
            self._error(task_id, "collect", error)
            return {"status": "needs_report", "reason": str(error)}

    def cleanup(self, task_id, confirm_no_background=False, _automatic=False):
        binding = self._binding()
        task = self._task(task_id)
        if not task["owned"] or task["pane_id"] == binding["pane_id"] or task["session_id"] == binding["thread_id"]:
            raise RuntimeErrorState("Refusing cleanup of unowned or Router resources")
        if not task["report"] or not Path(task["report_path"]).is_file():
            return {"status": "needs_report"}
        self._verify_saved_report(task)
        if task["role"] == "worker" and task["state"] not in ("accepted", "rejected"):
            return {"status": "awaiting_router_acceptance"}
        if task["report"]["background_jobs"] or (task["role"] == "worker" and not confirm_no_background):
            return {"status": "background_confirmation_required"}
        # Only the owning Router can request explicit cleanup. That request is
        # its report-consumption acknowledgement; automatic ticks never invent it.
        self._update(task_id, report_consumed=True)
        try:
            present = [a for a in self.herdr.agents() if a.get("pane_id") == task["pane_id"]]
            if (task["exit"] == "requested" and len(present) == 1
                    and session_id(present[0]) is None):
                # Herdr may clear Session metadata one observation before its
                # recognized-Agent row disappears. Await convergence; never
                # act on a metadata-less row as though ownership were proven.
                return {"status": "exit_pending", "reason": "Herdr Session metadata is settling"}
            if present and (len(present) != 1 or session_id(present[0]) != task["session_id"] or present[0].get("name") != task["name"]):
                raise RuntimeErrorState("Resource now belongs to a different Agent Session; no cleanup")
            if task["close"] != "confirmed" and any(p.get("pane_id") == task["pane_id"] for p in self.herdr.panes(binding["workspace_id"])):
                pane = self.herdr.pane_get(task["pane_id"])
                if pane.get("tab_id") != task["tab_id"] or str(Path(pane.get("foreground_cwd") or pane.get("cwd", "")).resolve()) != binding["cwd"]:
                    raise RuntimeErrorState("Pane layout/cwd changed; refusing cleanup of a reused resource")
                current_info = self.herdr.process_info(task["pane_id"])
                if current_info.get("background_processes"):
                    return {"status": "background_confirmation_required"}
                if task.get("shell_pid") and current_info.get("shell_pid") != task["shell_pid"]:
                    raise RuntimeErrorState("Owned shell process changed; refusing a reused Pane")
                token = getattr(self.herdr, "launch_token", lambda pane: None)(task["pane_id"])
                if token is not None and token != task["name"]:
                    raise RuntimeErrorState("Pane launch token changed; refusing another task's resource")
            if task["exit"] != "confirmed":
                info = self.herdr.process_info(task["pane_id"])
                if info["foreground_process_group_id"] != info["shell_pid"]:
                    if not set(codex_processes(info)) & set(task.get("agent_pids", [])):
                        raise RuntimeErrorState("Different foreground process; never send exit keys")
                    agent = self._live_agent(task)
                    if agent.get("agent_status") not in ("idle", "done"):
                        return {"status": "still_working"}
                    if task["exit"] != "requested":
                        self._update(task_id, exit="requested", exit_process=info)
                        self.herdr.exit_agent(task["name"])
                    info = self.herdr.process_info(task["pane_id"])
                if info["foreground_process_group_id"] != info["shell_pid"]:
                    return {"status": "exit_pending"}
                alive = getattr(self.herdr, "pid_alive", None)
                if callable(alive):
                    if any(alive(pid) for pid in task.get("agent_pids", [])):
                        return {"status": "exit_pending", "reason": "Owned Codex process is still alive or suspended"}
                elif present and present[0].get("agent_status") != "exited":
                    return {"status": "exit_pending", "reason": "Exit cannot be independently confirmed"}
                self._update(task_id, exit="confirmed")
            task = self._task(task_id)
            if task["archive"] != "confirmed" and (not _automatic or task["archive"] not in ("uncertain", "intent")):
                self._update(task_id, archive="intent")
                try:
                    if self.store.snapshot()["limits"]["archive_backend"] == "api":
                        if not self.codex:
                            raise RuntimeErrorState("Configured Codex backend unavailable")
                        receipt = self.codex.archive(task["session_id"])
                    else:
                        from super_agent.codex_adapter import archive_cli
                        receipt = archive_cli(task["session_id"])
                    self._update(task_id, archive="confirmed", archive_receipt=receipt)
                except (AdapterError, RuntimeErrorState) as error:
                    self._update(task_id, archive="uncertain" if getattr(error, "uncertain", False) else "failed")
                    self._error(task_id, "archive", error)
            task = self._task(task_id)
            if task["close"] != "confirmed":
                panes = self.herdr.panes(binding["workspace_id"])
                if any(p.get("pane_id") == task["pane_id"] for p in panes):
                    info = self.herdr.process_info(task["pane_id"])
                    if info.get("background_processes"):
                        return {"status": "background_confirmation_required"}
                    if info["foreground_process_group_id"] != info["shell_pid"]:
                        raise RuntimeErrorState("Pane acquired a new foreground process; refusing close")
                    self._update(task_id, close="intent")
                    self.herdr.close_pane(task["pane_id"])
                if any(p.get("pane_id") == task["pane_id"] for p in self.herdr.panes(binding["workspace_id"])):
                    return {"status": "close_pending"}
                self._update(task_id, close="confirmed")
            return self._task(task_id)
        except (AdapterError, RuntimeErrorState, KeyError) as error:
            self._error(task_id, "cleanup", error)
            return {"status": "cleanup_pending", "reason": str(error)}

    def recover(self):
        binding = self._binding()
        agents = self.herdr.agents()
        for task in list(self.store.snapshot()["tasks"].values()):
            if task["pane_id"] and task["launch"] in ("start_intent", "uncertain"):
                # Recover a definitively rejected start, never an ambiguous
                # timeout: only the exact persisted busy-precondition receipt
                # and original launch token prove it is safe to retry.
                error = next((e for e in reversed(task["errors"]) if e["phase"] == "launch"), None)
                try:
                    receipt = json.loads(error["details"]) if error else {}
                    code = json.loads(receipt.get("stderr", "{}" )).get("error", {}).get("code")
                except (ValueError, TypeError, AttributeError):
                    code = None
                token = getattr(self.herdr, "launch_token", lambda pane: None)
                if (code == "agent_pane_busy" and not any(a.get("pane_id") == task["pane_id"] for a in agents)
                        and token(task["pane_id"]) == task["name"]):
                    self._update(task["id"], launch="pane_created", state="ready")
            if not task["pane_id"] and task["launch"] in ("intent", "uncertain"):
                split_tab = task.get("split_tab")
                if task["layout"] == "router_right":
                    split_tab = binding["tab_id"]
                elif task["layout"] == "right":
                    split_tab = self._task(task["parent_task"])["tab_id"]
                if split_tab:
                    tab_ids = {split_tab}
                else:
                    tab_ids = {t["tab_id"] for t in self.herdr.tabs(binding["workspace_id"])
                               if t.get("label") == task.get("tab_label", task["name"])
                               and t["tab_id"] not in task.get("before_tabs", [])}
                if task["layout"] == "task_grid":
                    tab_ids.discard(binding["tab_id"])
                token = getattr(self.herdr, "launch_token", lambda pane: None)
                candidates = [p for p in self.herdr.panes(binding["workspace_id"])
                              if p["tab_id"] in tab_ids and p["pane_id"] != binding["pane_id"]
                              and p["pane_id"] not in task.get("before_panes", [])
                              and token(p["pane_id"]) == task["name"]]
                if len(candidates) == 1:
                    pane = candidates[0]
                    self._update(task["id"], pane_id=pane["pane_id"], tab_id=pane["tab_id"],
                                 launch="pane_created", state="ready")
            matches = [a for a in agents if a.get("name") == task["name"] and a.get("pane_id") == self._task(task["id"])["pane_id"]]
            if len(matches) == 1 and session_id(matches[0]):
                sid = session_id(matches[0])
                current = self._task(task["id"])
                if (sid == binding["thread_id"] or matches[0].get("tab_id") != current["tab_id"]
                        or current["pane_id"] == binding["pane_id"]):
                    self._error(task["id"], "recover", "Session or Pane no longer matches the owned layout")
                    continue
                if task["session_id"] and sid != task["session_id"]:
                    self._error(task["id"], "recover", "Live Session differs from ledger")
                    continue
                self._update(task["id"], session_id=sid, launch="confirmed")
                if not task.get("agent_pids"):
                    info = self.herdr.process_info(matches[0]["pane_id"])
                    pids = codex_processes(info)
                    if pids:
                        self._update(task["id"], agent_pids=pids, shell_pid=info["shell_pid"])
                if task["delivery"] in ("intent", "uncertain"):
                    # No blind re-prompt: only a matching original input proves delivery.
                    if self.codex:
                        try:
                            thread = self.codex.read_thread(sid)
                            if task["nonce"] in json.dumps(thread):
                                self._update(task["id"], delivery="sent", state="submitted")
                        except AdapterError:
                            pass
            if task["close"] == "intent" and not any(p.get("pane_id") == task["pane_id"] for p in self.herdr.panes(binding["workspace_id"])):
                self._update(task["id"], close="confirmed")
        if self.codex:
            state = self.store.snapshot()
            for key, effect in state["effects"].items():
                if effect["state"] in ("intent", "uncertain"):
                    try:
                        target = state["tasks"][effect["task_id"]]["session_id"] if effect.get("kind") == "worker_input" else binding["thread_id"]
                        needle = "SUPER_AGENT_INPUT " + effect["nonce"] if effect.get("kind") == "worker_input" else "SUPER_AGENT_EVENT " + key
                        thread = self.codex.read_thread(target)
                        if needle in json.dumps(thread):
                            with self.store.transaction() as current:
                                current["effects"][key]["state"] = "sent"
                    except AdapterError:
                        pass
        return {"status": "reconciled", "paused": self.store.snapshot()["paused"], "stopped": self.store.snapshot()["stopped"]}

    def decide(self, task_id, decision, evidence_files, goal_progress=False):
        self._binding()
        if decision not in ("accepted", "needs_fix", "blocked", "rejected"):
            raise RuntimeErrorState("Invalid Router decision")
        task = self._task(task_id)
        if not task["report"]:
            raise RuntimeErrorState("Cannot decide without a complete delivered report")
        self._verify_saved_report(task)
        evidence = snapshot_files(evidence_files)
        if not evidence:
            raise RuntimeErrorState("Router decision requires evidence")
        delivered_files = task.get("delivered_files", task["source_files"])
        inputs_changed = snapshot_files([f["path"] for f in delivered_files], allow_missing=True) != delivered_files
        if inputs_changed and decision != "rejected":
            raise RuntimeErrorState("Decision references stale inputs")
        with self.store.transaction() as state:
            state["tasks"][task_id].update(state=decision, decision_evidence=evidence, goal_progress=bool(goal_progress) and not inputs_changed, report_consumed=True, superseded_inputs=inputs_changed)
            self._event(state, "task.decided", task_id, decision=decision, goal_progress=bool(goal_progress) and not inputs_changed)
        return self._task(task_id)

    def pause(self, value):
        self._binding()
        with self.store.transaction() as state:
            if state["stopped"] and not value:
                raise RuntimeErrorState("Explicitly stopped work cannot auto-resume")
            state["paused"] = bool(value)
            self._event(state, "runtime.paused" if value else "runtime.resumed")
        return {"paused": bool(value)}

    @staticmethod
    def _wall_mode(state):
        policy = state.get("scheduling_policy")
        # A missing policy is legacy bounded behavior, not permission to
        # silently discard an existing configured deadline on software reload.
        if policy is None:
            return "bounded"
        if not isinstance(policy, dict) or policy.get("wall_mode") not in ("bounded", "router_controlled"):
            raise RuntimeErrorState("Invalid scheduling wall policy")
        return policy["wall_mode"]

    def set_scheduling_policy(self, wall_mode, reason):
        binding = self._binding()
        if wall_mode not in ("bounded", "router_controlled"):
            raise RuntimeErrorState("wall_mode must be bounded or router_controlled")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise RuntimeErrorState("Scheduling policy change requires a nonempty bounded reason")
        with self.store.transaction() as state:
            previous = self._wall_mode(state)
            if previous == wall_mode and state.get("scheduling_policy") is not None:
                return {"status": "unchanged", "scheduling_policy": state["scheduling_policy"],
                        "paused": state["paused"], "stopped": state["stopped"]}
            policy = {**(state.get("scheduling_policy") or {}), "wall_mode": wall_mode, "changed_at": self.clock(),
                      "changed_by": binding["thread_id"], "reason": reason.strip()}
            state["scheduling_policy"] = policy
            self._event(state, "scheduling.policy_changed", previous_wall_mode=previous,
                        wall_mode=wall_mode, router_thread_id=binding["thread_id"], reason=reason.strip())
            return {"status": "policy_changed", "scheduling_policy": policy,
                    "paused": state["paused"], "stopped": state["stopped"]}

    @staticmethod
    def _task_mode(state):
        policy = state.get("scheduling_policy")
        if policy is None:
            policy = {}
        if not isinstance(policy, dict):
            raise RuntimeErrorState("Invalid scheduling task policy")
        mode = policy.get("task_mode", "bounded")
        if mode not in ("bounded", "router_controlled"):
            raise RuntimeErrorState("Invalid scheduling task policy")
        return mode

    @classmethod
    def _task_budget_exhausted(cls, state):
        return (cls._task_mode(state) == "bounded" and
                len(state["tasks"]) >= state["limits"]["max_tasks"])

    def set_task_policy(self, task_mode, reason):
        """Change only the cumulative task gate, preserving historical limits."""
        binding = self._binding()
        if task_mode not in ("bounded", "router_controlled"):
            raise RuntimeErrorState("task_mode must be bounded or router_controlled")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise RuntimeErrorState("Task policy change requires a nonempty bounded reason")
        with self.store.transaction() as state:
            previous = self._task_mode(state)
            if previous == task_mode:
                return {"status": "unchanged", "task_mode": previous,
                        "paused": state["paused"], "stopped": state["stopped"]}
            # Legacy ledgers retain their original bounded wall behavior.
            policy = dict(state.get("scheduling_policy") or {"wall_mode": "bounded"})
            policy.update(task_mode=task_mode, task_changed_at=self.clock(),
                          task_changed_by=binding["thread_id"], task_reason=reason.strip())
            state["scheduling_policy"] = policy
            self._event(state, "scheduling.task_policy_changed", previous_task_mode=previous,
                        task_mode=task_mode, router_thread_id=binding["thread_id"],
                        reason=reason.strip())
            return {"status": "task_policy_changed", "task_mode": task_mode,
                    "historical_max_tasks": state["limits"]["max_tasks"],
                    "tasks_used": len(state["tasks"]),
                    "paused": state["paused"], "stopped": state["stopped"]}

    def stop(self):
        self._binding()
        with self.store.transaction() as state:
            state["stopped"] = True
            state["goal"]["state"] = "stopped"
            self._event(state, "runtime.stopped", action="no_forced_kill")
        return {"stopped": True}

    def finish(self, criteria_evidence):
        self._binding()
        state = self.store.snapshot()
        if state["paused"] or state["stopped"]:
            raise RuntimeErrorState("Cannot finish paused/stopped work")
        if state["goal"]["state"] == "awaiting_goal":
            raise RuntimeErrorState("Choose a goal before finishing")
        ids = {c["id"] for c in state["goal"]["criteria"]}
        if set(criteria_evidence) != ids:
            raise RuntimeErrorState("Every original criterion needs explicit evidence")
        verified = {key: snapshot_files(paths) for key, paths in criteria_evidence.items()}
        if any(not value for value in verified.values()):
            raise RuntimeErrorState("Empty final acceptance evidence")
        unfinished = [t for t in state["tasks"].values() if t["state"] not in ("accepted", "rejected") or (t["pane_id"] and (t["close"] != "confirmed" or t["archive"] != "confirmed"))]
        if unfinished:
            raise RuntimeErrorState("Undecided tasks, live resources, or incomplete review cleanup remain")
        with self.store.transaction() as current:
            current["goal"].update(state="complete", evidence=verified)
            self._event(current, "goal.complete", note="Router supplied criterion evidence; runtime does not certify scientific quality")
        return self.store.snapshot()["goal"]

    def events(self, after=0):
        return [event for event in self.store.snapshot()["events"] if event["seq"] > after]

    def status(self):
        state = self.store.snapshot()
        state["effective_max_tasks"] = (state["limits"]["max_tasks"]
                                        if self._task_mode(state) == "bounded" else None)
        if state.get("scheduling_policy") is None:
            state["scheduling_policy"] = {"wall_mode": "bounded", "source": "legacy_default"}
        state["global_scheduling_deadline"] = (state["created_at"] + state["limits"]["wall_seconds"]
                                                if state["created_at"] is not None and self._wall_mode(state) == "bounded" else None)
        for task in state["tasks"].values():
            task.pop("prompt", None)
            task.pop("candidate_report", None)
            report = task.get("report")
            if report:
                task["report"] = {"verdict": report["verdict"], "summary": report["summary"][:600]}
            task["errors"] = task.get("errors", [])[-3:]
        state["events"] = state["events"][-20:]
        return state

    def ack(self, seq):
        with self.store.transaction() as state:
            if seq < state["acked_seq"] or seq > len(state["events"]):
                raise RuntimeErrorState("Invalid event acknowledgement")
            state["acked_seq"] = seq
        return {"acked_seq": seq}

    def _watchdog(self):
        state = self.store.snapshot()
        if state["paused"] or state["stopped"] or state["goal"]["state"] != "active":
            return
        previous = [t for t in state["tasks"].values() if t["role"] == "watchdog"]
        if self._task_budget_exhausted(state) or len(previous) >= state["limits"]["max_watchdogs"] or any(t["close"] != "confirmed" for t in previous):
            return
        workers = [t for t in state["tasks"].values() if t["role"] == "worker"]
        if not workers:
            return
        delivered = [e for e in state["events"] if e["kind"] == "task.delivered" and state["tasks"][e["task_id"]]["role"] == "worker" and str(e["seq"]) not in state["watchdog_triggers"]]
        interval = state["limits"]["watchdog_interval"]
        last = max([t["created_at"] for t in previous] + [state["created_at"]])
        if not delivered and (not interval or self.clock() - last < interval):
            return
        trigger = str(delivered[0]["seq"]) if delivered else "interval:" + str(len(previous))
        prompt = "Independently check actual evidence for goal progress, wasted/repeated work, engineering-only success, budgets and a faster authorized next action. Do not edit or start experiments. Read ledger: " + str(self.store.path)
        task = self.enqueue("watchdog", prompt, "watchdog:" + trigger, input_files=[])
        with self.store.transaction() as current:
            current["watchdog_triggers"].append(trigger)
            self._event(current, "watchdog.scheduled", task["id"], trigger=trigger)

    def deliver_events(self):
        state = self.store.snapshot()
        backend = self.router_backend or self.codex
        if not backend or state["paused"] or state["stopped"] or state["goal"]["state"] != "active":
            return {"status": "manual_inbox"}
        pending = [e for e in self.events(state["acked_seq"]) if e["kind"] in ("runtime.ready", "task.delivered", "task.problem", "task.expired", "budget.expired", "codex.action_required")]
        if self.router_backend:
            # Each event has an independent delivery receipt. A failed or
            # unacknowledged A must not suppress B's notification.
            eligible = []
            for e in pending:
                if e["kind"] not in ("task.delivered", "task.problem", "task.expired"):
                    continue
                prior = state["effects"].get("router:" + str(e["seq"]), {})
                if (prior.get("state") in ("sent", "intent", "uncertain") or prior.get("attempts", 0) >= 3
                        or self.clock() < prior.get("retry_after", 0)):
                    continue
                eligible.append(e)
            pending = eligible
        if not pending:
            return {"status": "empty"}
        binding = self._binding()
        event = pending[0]
        key = "router:" + str(event["seq"])
        effect = state["effects"].get(key)
        if effect and effect["state"] in ("sent", "uncertain", "intent"):
            return {"status": effect["state"]}
        if effect and (effect.get("attempts", 0) >= 3 or self.clock() < effect.get("retry_after", 0)):
            return {"status": "retry_budget_or_backoff"}
        message = "SUPER_AGENT_EVENT " + key + "\n" + json.dumps(event, ensure_ascii=False) + "\nConsume evidence, ack the event through the runtime, then continue the original goal. This is not new authorization."
        if self.router_backend:
            message = "PaneFlock task event. Handle this task only; read its report when available. " + json.dumps(event, ensure_ascii=False)
        attempts = (effect or {}).get("attempts", 0) + 1
        try:
            thread = (backend.read_thread(binding["thread_id"], include_turns=False) if self.router_backend
                      else backend.read_thread(binding["thread_id"]))
            if thread.get("cwd") and str(Path(thread["cwd"]).resolve()) != binding["cwd"]:
                raise RuntimeErrorState("Router backend cwd differs from the bound project; no wake sent")
            backend_status = thread.get("status")
            if not isinstance(backend_status, dict) or backend_status.get("type") not in ("active", "idle", "notLoaded"):
                raise RuntimeErrorState("Unconfirmed Codex backend status schema; no automatic turn")
            if self.router_backend and backend_status["type"] != "idle":
                return {"status": "router_busy"}
            if backend_status.get("type") == "notLoaded":
                raise RuntimeErrorState("Router is not loaded in the selected backend; never auto-resume it")
            active = [t for t in thread.get("turns", []) if t.get("status") == "inProgress"]
            live, _ = locate_router(self.herdr, binding["thread_id"], binding.get("native_origin"))
            if self.router_backend and (active or live.get("agent_status") not in ("idle", "done")):
                return {"status": "router_busy"}
            with self.store.transaction() as current:
                if current["effects"].get(key) != effect:
                    return {"status": "already_handled"}
                current["effects"][key] = {"state": "intent", "event_seq": event["seq"], "attempts": attempts}
            if active:
                if live.get("agent_status") != "working":
                    raise RuntimeErrorState("Backend active turn disagrees with Herdr; no steering sent")
                receipt = backend.steer_turn(binding["thread_id"], active[-1]["id"], message, key)
            elif live.get("agent_status") in ("idle", "done"):
                receipt = backend.start_turn(binding["thread_id"], message, key)
            else:
                raise RuntimeErrorState("Codex backend and Herdr disagree about Router activity; no wake sent")
            with self.store.transaction() as current:
                current["effects"][key].update(state="sent", receipt=receipt)
            return {"status": "sent", "event_seq": event["seq"]}
        except (AdapterError, RuntimeErrorState, IdentityError) as error:
            with self.store.transaction() as current:
                current["effects"][key] = {
                    "event_seq": event["seq"], "attempts": attempts,
                    "state": "uncertain" if getattr(error, "uncertain", False) else "failed",
                    "error": str(error), "retry_after": self.clock() + 5 * 2 ** (attempts - 1)}
            return {"status": "delivery_pending", "reason": str(error)}

    def submit_report(self, task_id, text):
        task = self._task(task_id)
        parse_report(text, task)
        self._update(task_id, candidate_report=text)
        return {"status": "candidate_saved_not_accepted"}

    def ack_report(self, task_id, report_sha256):
        task = self._task(task_id)
        if not task.get("report") or report_sha256 != task.get("report_sha256"):
            raise RuntimeErrorState("Report consumption acknowledgement does not match saved complete report")
        self._verify_saved_report(task)
        self._update(task_id, report_consumed=True)
        return {"status": "report_consumed", "task_id": task_id}

    def read_report(self, task_id):
        """Return only an owned complete report; not an arbitrary file read.

        Reading neither accepts the task nor acknowledges consumption.
        """
        self._binding()
        task = self._task(task_id)
        if not task.get("report"):
            raise RuntimeErrorState("No complete report is available")
        expected = self.store.root / "reports" / (str(uuid.UUID(task_id)) + ".txt")
        path = Path(task["report_path"])
        if path != expected or path.is_symlink() or path.parent.is_symlink():
            raise RuntimeErrorState("Report path is not the owned internal report")
        self._verify_saved_report(task)
        return {"task_id": task_id, "report": task["report"], "text": path.read_text(encoding="utf-8"),
                "report_path": str(path), "sha256": task["report_sha256"]}

    def _verify_saved_report(self, task):
        path = Path(task["report_path"])
        if not path.is_file() or path.stat().st_size > 1024 * 1024 or hashlib.sha256(path.read_bytes()).hexdigest() != task["report_sha256"]:
            raise RuntimeErrorState("Saved complete report is missing, changed or oversized; no cleanup/acceptance")

    def retry_archive(self, task_id):
        """Explicit retry of the same immutable owned UUID, never a new target."""
        task = self._task(task_id)
        if not task["owned"] or task["exit"] != "confirmed" or not task.get("report_consumed"):
            raise RuntimeErrorState("Archive retry requires an exited, owned, consumed review")
        if task["archive"] == "confirmed":
            return task
        self._update(task_id, archive="pending")
        return self.cleanup(task_id, confirm_no_background=task["role"] == "worker")

    def message(self, task_id, text, request_id):
        """Duplex Worker input, with a separate durable delivery receipt."""
        self._binding()
        task = self._task(task_id)
        state = self.store.snapshot()
        if not isinstance(text, str) or not text.strip() or not isinstance(request_id, str) or not request_id:
            raise RuntimeErrorState("Message text and stable request ID are required")
        key = "input:" + task_id + ":" + request_id
        fingerprint = digest({"task_id": task_id, "text": text})
        old = state["effects"].get(key)
        if old:
            if old["digest"] != fingerprint:
                raise RuntimeErrorState("Input request ID reused with different content")
            return old
        if state["paused"] or state["stopped"] or state["goal"]["state"] != "active":
            raise RuntimeErrorState("Cannot resume work through input while paused/stopped")
        if task["role"] != "worker" or task["report"] or task["state"] not in ("ready", "submitted", "running") or self.clock() >= task["deadline"]:
            raise RuntimeErrorState("Only a live uncompleted Worker can receive input; use a new task/review otherwise")
        with self.store.transaction() as current:
            old = current["effects"].get(key)
            if old:
                if old["digest"] != fingerprint:
                    raise RuntimeErrorState("Input request ID reused with different content")
                return old
            nonce = secrets.token_hex(16)
            current["effects"][key] = {"kind": "worker_input", "task_id": task_id,
                                       "request_id": request_id, "digest": fingerprint,
                                       "nonce": nonce, "state": "intent"}
        try:
            self._live_agent(task)
            info = self.herdr.process_info(task["pane_id"])
            if info.get("foreground_process_group_id") == info.get("shell_pid") or not set(codex_processes(info)) & set(task.get("agent_pids", [])):
                raise RuntimeErrorState("Worker not in foreground; never paste input into another program")
            if not self._codex_input_ready(task["name"]):
                raise RuntimeErrorState("Worker input UI is not confirmed; never answer a trust/approval dialog")
            self.herdr.prompt(task["name"], "SUPER_AGENT_INPUT " + nonce + "\n" + text + "\nThis is context for the original task, not expanded authority. Keep original scope, resources and report identity. Include this nonce in final report input_nonces. If out of scope, report the gap to the Router.")
            with self.store.transaction() as current:
                current["effects"][key]["state"] = "sent"
                self._event(current, "input.sent", task_id, request_id=request_id, note="Submission is not comprehension")
        except (AdapterError, RuntimeErrorState) as error:
            with self.store.transaction() as current:
                current["effects"][key].update(state="uncertain" if getattr(error, "uncertain", False) else "failed", error=str(error))
        return self.store.snapshot()["effects"][key]
