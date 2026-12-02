"""Run the interactive Router in the calling terminal and supervise its local bridge."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from super_agent.chat_guide import ROUTING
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


@contextmanager
def chat_config(codex, root):
    # A deferred MCP tool may have no model-visible description until called.
    # Supply the routing decision in the lead's context before tool discovery.
    reader = CodexAdapter(command=[codex, "app-server"])
    try:
        config = reader.read_config(Path.cwd())
        existing = config["developer_instructions"]
    finally:
        reader.close()
    mcp = ["-c", "mcp_servers.paneflock_chat.command=" + json.dumps(sys.executable, ensure_ascii=False),
           "-c", "mcp_servers.paneflock_chat.args=" + json.dumps(
               ["-I", "-m", "super_agent.chat_guide", str(root)], ensure_ascii=False),
           "-c", 'mcp_servers.paneflock_chat.env_vars=["PANEFLOCK_DISPATCH_TOKEN"]',
           # Approval applies only to the four tools served by this installed module.
           "-c", 'mcp_servers.paneflock_chat.default_tools_approval_mode="approve"',
           "-c", 'features.shell_tool=false', "-c", 'features.multi_agent=false',
           "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
    other_servers = [json.dumps(name) + "={enabled=false}" for name in config.get("mcp_servers") or {}
                     if name != "paneflock_chat"]
    if other_servers:
        mcp[:0] = ["-c", "mcp_servers={" + ",".join(other_servers) + "}"]
    mcp += ["-c", "features.goals=false", "-c", "features.sleep_tool=false",
            "-c", 'web_search="disabled"', "-c", "features.apps=false"]
    if not existing:
        yield ["-c", "developer_instructions=" + json.dumps(ROUTING, ensure_ascii=False), *mcp]
        return
    # Keep the user's existing text out of process listings. Only this TUI
    # selects the private profile; normal Codex project-layer precedence applies.
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=home,
                                     prefix="paneflock-", suffix=".config.toml") as profile:
        profile.write("developer_instructions = " + json.dumps(existing + "\n\n" + ROUTING,
                                                               ensure_ascii=False) + "\n")
        profile.flush()
        name = Path(profile.name).name.removesuffix(".config.toml")
        yield ["--profile", name, *mcp]


@contextmanager
def interactive_signals():
    # The TUI owns Ctrl-C. Hangup/termination must unwind the private server
    # and socket even when the enclosing shell disappears during binding.
    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    previous = {}
    try:
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, (lambda *_: None) if sig == signal.SIGINT else stop)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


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
    pinned = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "paneflock/codex"
    codex = shutil.which(os.environ.get("PANEFLOCK_CODEX") or (str(pinned) if pinned.exists() else "codex"))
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
    token = secrets.token_hex(32)
    with (chat_config(codex, root) as config, interactive_signals(),
          tempfile.TemporaryDirectory(prefix="pf-router-", dir="/tmp") as tmp):
        # The TUI and notifier attach to this run's own backend. No shared
        # daemon, foreground keystrokes or focus-based targeting is involved.
        sock = Path(tmp) / "codex.sock"
        address = "unix://" + str(sock)
        env = {**os.environ, "SUPER_AGENT_STATE_DIR": str(root)}
        with (root / "router-server.log").open("ab") as log:
            server = subprocess.Popen([codex, *config, "app-server", "--listen", address],
                                      env={**env, "PANEFLOCK_DISPATCH_TOKEN": token},
                                      stdin=subprocess.DEVNULL, stdout=log, stderr=log, process_group=0)
        backend = CodexAdapter(url=address)
        frontend = None
        try:
            deadline = time.monotonic() + 15
            while not sock.is_socket():
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise ValueError(f"Private Codex backend did not start. See {root}/router-server.log")
                time.sleep(.05)
            prompt = []
            if args.goal:
                note = "Initial worker assignments have already been queued. Return the receipts." if args.task else "Dispatch this request and return its receipt."
                prompt = [note + "\n" + args.goal + "\nAcceptance: " + json.dumps(args.criterion, ensure_ascii=False)]
            frontend = subprocess.Popen([codex, "--remote", address, *prompt], env=env)
            return supervise(frontend, args, store, herdr, pane, instance, backend, token)
        finally:
            backend.close()
            for child in (frontend, server):
                if child is not None and child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()


def supervise(process, args, store, herdr, pane, instance, backend, token):
    root = store.root
    try:
        thread_id = router_identity(herdr, pane, process, instance, timeout=None if args.goal is None else 120)
        if thread_id is None:
            return process.poll() or 0
        runtime = Runtime(store, herdr, report_reader=read_final_message)
        runtime.dispatch_token, runtime.router_backend = token, backend
        binding = runtime.bind(thread_id, Path.cwd(), "Dispatch independent user requests.",
                               [{"id": "dispatch", "description": "Assess each assignment independently."}],
                               {"max_watchdogs": 0})
        if binding["pane_id"] != pane["pane_id"] or binding["instance_id"] != instance:
            raise ValueError("New Codex identity no longer matches the launching pane")
        for index, task in enumerate(args.task, 1):
            runtime.enqueue("worker", f"{args.goal}\nAssignment: {task}\nAcceptance: {args.criterion}",
                            f"initial-{index}", write_paths=args.write_path)
        serve(runtime, owner_alive=lambda: process.poll() is None)
    except (AdapterError, OSError, ValueError, KeyError) as error:
        (root / "launch-error.txt").write_text(str(error) + "\n", encoding="utf-8")
        print(f"Super Agent: {error}", file=sys.stderr, flush=True)
        return 1
    return process.poll() or 0
