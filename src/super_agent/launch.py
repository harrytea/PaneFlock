"""Run the interactive Router in the calling terminal and supervise its local bridge."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from super_agent.cli import serve, state_directory
from super_agent.codex_adapter import read_final_message
from super_agent.herdr_adapter import AdapterError, HerdrAdapter
from super_agent.runtime import Runtime, codex_processes, session_id
from super_agent.state_store import StateStore


def owned_process(pid, ancestor):
    """A wrapper may exec the native CLI or start it as a child."""
    if ancestor <= 0:
        return False
    visited = set()
    while pid > 1 and pid not in visited:
        visited.add(pid)
        if pid == ancestor:
            return True
        try:
            if sys.platform == "darwin":
                parent = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "ppid="],
                                        capture_output=True, text=True, check=True, timeout=2)
                pid = int(parent.stdout.strip())
            else:
                fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
                pid = int(fields[1])
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return False
    return False


def router_identity(herdr, pane, process, instance, timeout=120):
    deadline = time.monotonic() + timeout
    while process.poll() is None and time.monotonic() < deadline:
        if herdr.instance_id() != instance:
            raise ValueError("Herdr instance changed during launch")
        live = [agent for agent in herdr.agents() if agent["pane_id"] == pane["pane_id"]]
        if len(live) == 1 and session_id(live[0]):
            if any(live[0].get(k) != pane[k] for k in ("workspace_id", "tab_id")):
                raise ValueError("Router moved during launch")
            info = herdr.process_info(pane["pane_id"])
            if (info.get("foreground_process_group_id") == os.getpgrp()
                    and any(owned_process(pid, process.pid) for pid in codex_processes(info))
                    and process.poll() is None):
                return session_id(live[0])
        time.sleep(0.35)
    raise ValueError("Codex exited or Herdr did not register this foreground Codex session in time. Run paneflock check and review Codex hook trust in the TUI.")


def router_prompt(root, args):
    # Absolute invocation also works when a shared tool shell drops the venv PATH.
    cli = shlex.join([sys.executable, "-I", "-m", "super_agent", "--state-dir", str(root)])
    return f"""Coordinate this goal using the installed local CLI. The command prefix is:
{cli}
The launcher is binding this conversation. Poll status for readiness. Read launch-error.txt in {root} if binding fails.
Initial Worker assignments already queued by the launcher: {json.dumps(args.task, ensure_ascii=False)}.
When that list is empty, choose a bounded part of the goal and dispatch it to a visible Worker first.
Use enqueue --role worker --request-id KEY --prompt-file FILE; include --write-path PATH for each requested output.
Use enqueue --role reviewer for an independent read-only review when needed.
Reuse the request ID on retry. Never repeat an assignment already listed in status.
Workers use visible independent Codex conversations in a shared Tasks tab with up to eight panes. Use only this CLI for delegation.
Keep the user updated from this conversation. Poll status until each assigned task delivers.
Read each complete report with read-report --task-id ID, verify its work and any surviving jobs,
and use the verified artifact or the report_path returned by read-report as evidence. Record acceptance using decide --task-id ID --decision accepted --evidence FILE.
Then cleanup --task-id ID --confirm-no-background until exit, archive and close are all confirmed.
Use finish --evidence-file FILE with a JSON mapping from each criterion ID to its verified files.
You own the final result. Acceptance criteria: {json.dumps(args.criterion or [args.goal], ensure_ascii=False)}.
User goal:
{args.goal}"""


def launch(args):
    if args.thread_id or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID"):
        raise ValueError("Start run from an interactive Herdr shell. Use activate for an existing Codex conversation.")
    if not args.goal.strip() or any(not s.strip() for s in [*args.task, *args.criterion]):
        raise ValueError("Goal, tasks and criteria must contain text")
    if args.write_path and len(args.task) != 1:
        raise ValueError("--write-path requires exactly one initial --task")
    herdr = HerdrAdapter()
    herdr.ensure_context()
    if not sys.stdin.isatty() or os.tcgetpgrp(0) != os.getpgrp():
        raise ValueError("Run from the foreground of an interactive Herdr shell")
    codex = shutil.which("codex")
    if not codex:
        raise ValueError("codex is missing from PATH")
    instance = herdr.instance_id()
    pane = herdr._json(["pane", "current", "--current"])["pane"]
    if pane["pane_id"] != os.environ.get("HERDR_PANE_ID") or any(
            agent["pane_id"] == pane["pane_id"] for agent in herdr.agents()):
        raise ValueError("The calling pane must be a free Herdr shell")
    if args.state_dir:
        root = state_directory(args.state_dir, None)
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "super-agent-cli/runs"
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="run-", dir=base)).resolve()
    store = StateStore(root)
    print(f"Super Agent state: {root}", flush=True)
    criteria = [{"id": f"c{i}", "description": desc}
                for i, desc in enumerate(args.criterion or [args.goal], 1)]
    env = {**os.environ, "SUPER_AGENT_STATE_DIR": str(root)}
    process = subprocess.Popen([codex, "--no-daemon", router_prompt(root, args)], env=env)
    failed = False
    try:
        thread_id = router_identity(herdr, pane, process, instance)
        runtime = Runtime(store, herdr, report_reader=read_final_message)
        binding = runtime.bind(thread_id, Path.cwd(), args.goal, criteria, {"max_watchdogs": 0})
        if binding["pane_id"] != pane["pane_id"] or binding["instance_id"] != instance:
            raise ValueError("New Codex identity no longer matches the launching pane")
        for index, task in enumerate(args.task, 1):
            runtime.enqueue("worker", task, f"initial-{index}", write_paths=args.write_path)
        serve(runtime, owner_alive=lambda: process.poll() is None)
    except (AdapterError, OSError, ValueError, KeyError) as error:
        (root / "launch-error.txt").write_text(str(error) + "\n", encoding="utf-8")
        print(f"Super Agent: {error}", file=sys.stderr, flush=True)
        failed = True
    # Codex owns the interactive terminal. The user may keep the main chat open
    # after shutting down the bridge, including after a binding error.
    return process.wait() or int(failed)
