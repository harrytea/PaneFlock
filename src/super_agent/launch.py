"""Run the interactive Router in the calling terminal and supervise its local bridge."""

from contextlib import contextmanager, nullcontext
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
from super_agent.codex_adapter import CodexAdapter, read_final_message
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
    deadline = None if timeout is None else time.monotonic() + timeout
    while process.poll() is None and (deadline is None or time.monotonic() < deadline):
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
        time.sleep(1 if deadline is None else 0.35)
    if deadline is None and process.poll() is not None:
        return None
    raise ValueError("Codex exited or Herdr did not register this foreground Codex session in time. Run paneflock check and review Codex hook trust in the TUI.")


ROUTING = """You are the lead in an interactive PaneFlock conversation. Decide how to carry out each user request.
Answer conversation, brainstorming and simple single questions directly. Once the user asks for work, identify the results they need and which can be obtained independently. When there are independent investigations or deliverables, assign each to a visible PaneFlock worker before waiting for results. Choose the number and scope yourself. The user's ordinary request is sufficient; no delegation keywords or staffing decision are needed. Respect explicit preferences to work alone or use a specific division of work.
Keep tightly coupled steps together. When one assignment needs another's output, sequence them or use --dependency. Ask only for missing task information that prevents useful work. Verify and combine the results in the main conversation."""


WORKFLOW = """Use enqueue --role worker --request-id KEY --prompt-file FILE; include --write-path PATH for each requested output.
Use enqueue --role reviewer for an independent read-only review when needed.
Reuse the request ID on retry. Never repeat an assignment already listed in status.
Workers use visible independent Codex conversations in a shared Tasks tab with up to eight panes. Use only this CLI for delegation.
Keep the user updated from this conversation. Poll status until each assigned task delivers.
Read each complete report with read-report --task-id ID, verify its work and any surviving jobs,
and use the verified artifact or the report_path returned by read-report as evidence. Record acceptance using decide --task-id ID --decision accepted --evidence FILE.
Then cleanup --task-id ID --confirm-no-background until exit, archive and close are all confirmed.
Use finish --evidence-file FILE with a JSON mapping from each criterion ID to its verified files.
You own the final result."""


def router_prompt(root, args):
    # Absolute invocation also works when a shared tool shell drops the venv PATH.
    cli = shlex.join([sys.executable, "-I", "-m", "super_agent", "--state-dir", str(root)])
    return f"""Coordinate this goal using the installed local CLI. The command prefix is:
{cli}
The launcher is binding this conversation. Poll status for readiness. Read launch-error.txt in {root} if binding fails.
Initial Worker assignments already queued by the launcher: {json.dumps(args.task, ensure_ascii=False)}.
Use the CLI above for independent work. Honor the preassigned tasks above and apply this routing policy to work still to be assigned:
{ROUTING}
{WORKFLOW} Acceptance criteria: {json.dumps(args.criterion or [args.goal], ensure_ascii=False)}.
User goal:
{args.goal}"""


@contextmanager
def chat_config(codex, root):
    # A deferred MCP tool may have no model-visible description until called.
    # Supply the routing decision in the lead's context before tool discovery.
    routing = ROUTING + ("\nFor independent assignments, use the paneflock_chat delegation_guide "
                         "before inspecting the inputs. It provides this run's CLI and cleanup workflow.")
    reader = CodexAdapter(command=[codex, "app-server"])
    try:
        existing = reader.developer_instructions(Path.cwd())
    finally:
        reader.close()
    mcp = ["-c", "mcp_servers.paneflock_chat.command=" + json.dumps(sys.executable, ensure_ascii=False),
           "-c", "mcp_servers.paneflock_chat.args=" + json.dumps(
               ["-I", "-m", "super_agent.chat_guide", str(root)], ensure_ascii=False)]
    if not existing:
        yield ["-c", "developer_instructions=" + json.dumps(routing, ensure_ascii=False), *mcp]
        return
    # Keep the user's existing text out of process listings. Only this TUI
    # selects the private profile; normal Codex project-layer precedence applies.
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=home,
                                     prefix="paneflock-", suffix=".config.toml") as profile:
        profile.write("developer_instructions = " + json.dumps(existing + "\n\n" + routing,
                                                               ensure_ascii=False) + "\n")
        profile.flush()
        name = Path(profile.name).name.removesuffix(".config.toml")
        yield ["--profile", name, *mcp]


def launch(args):
    if args.thread_id or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID"):
        raise ValueError("Start run from an interactive Herdr shell. Use activate for an existing Codex conversation.")
    chat = args.goal is None
    if chat and (args.task or args.criterion or args.write_path):
        raise ValueError("Supply a goal when using --task, --criterion or --write-path")
    if (args.goal is not None and not args.goal.strip()) or any(not s.strip() for s in [*args.task, *args.criterion]):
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
    options = chat_config(codex, root) if chat else nullcontext([router_prompt(root, args)])
    with options as config:
        env = {**os.environ, "SUPER_AGENT_STATE_DIR": str(root)}
        process = subprocess.Popen([codex, "--no-daemon", *config], env=env)
        return supervise(process, args, store, herdr, pane, instance)


def supervise(process, args, store, herdr, pane, instance):
    chat = args.goal is None
    root = store.root
    descriptions = args.criterion or ([args.goal] if args.goal else [])
    criteria = [{"id": f"c{i}", "description": text} for i, text in enumerate(descriptions, 1)]
    failed = False
    try:
        thread_id = router_identity(herdr, pane, process, instance, timeout=None if chat else 120)
        if thread_id is None:
            return process.wait()
        runtime = Runtime(store, herdr, report_reader=read_final_message)
        binding = runtime.bind(thread_id, Path.cwd(), args.goal, criteria, {"max_watchdogs": 0}, chat=chat)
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
