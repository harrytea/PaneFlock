"""Attach to two hookless TUIs in one project and dispatch from an existing chat."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dispatcher import DispatchFixture
from herdr_panes import private_herdr
from super_agent.codex_adapter import CodexAdapter


class Model(DispatchFixture):
    def respond(self, request):
        if "Connect PaneFlock" in str(request["input"]) and "SA_RESULT_BEGIN:" not in str(request["input"]):
            return {"id": "msg_pair", "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "Pairing message received"}]}
        return super().respond(request)


def run():
    with tempfile.TemporaryDirectory(prefix="pf-attach-") as directory, ThreadingHTTPServer(
            ("127.0.0.1", 0), Model) as model:
        root = Path(directory).resolve()
        home = root / ".codex"
        home.mkdir()
        config = home / "config.toml"
        config.write_text('check_for_update_on_startup=false\nmodel="fixture"\nmodel_provider="fixture"\n'
                          '[model_providers.fixture]\nname="fixture"\nwire_api="responses"\n'
                          f'base_url="http://127.0.0.1:{model.server_port}/v1"\n'
                          f'[projects.{json.dumps(str(root))}]\ntrust_level="trusted"\n')
        model.release_b = threading.Event()
        model.release_b.set()
        threading.Thread(target=model.serve_forever, daemon=True).start()
        base = {"PATH": os.environ["PATH"], "HOME": str(root), "CODEX_HOME": str(home), "NO_PROXY": "127.0.0.1"}
        socket = "unix://" + str(root / "shared.sock")
        with subprocess.Popen(["codex", "app-server", "--listen", socket], env=base, cwd=root,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as shared:
            try:
                with private_herdr(root, "/bin/bash", base) as (env, master):
                    def herdr(*args):
                        return subprocess.check_output(["herdr", "--session", "pf-check", *args], env=env,
                                                       cwd=root, text=True, timeout=8)

                    def panes():
                        return json.loads(herdr("pane", "list"))["result"]["panes"]

                    def wait(predicate, label, seconds=45):
                        until = time.monotonic() + seconds
                        while time.monotonic() < until:
                            try:
                                os.read(master, 65536)
                            except BlockingIOError:
                                pass
                            if predicate():
                                return
                            time.sleep(.15)
                        raise AssertionError(label + ": " + str(panes()))

                    def screen(pane):
                        return herdr("pane", "read", pane, "--source", "recent-unwrapped")

                    def threads():
                        return {p.stem for p in (home / "thread-writer-locks").glob("[0-9a-f]*.lock")}

                    def cli(thread, module, *args, context=None, ok=True):
                        cmd = [sys.executable, "-I", "-m", module, *args]
                        result = subprocess.run(cmd, cwd=root, env={**base, **(context or {}), "CODEX_THREAD_ID": thread},
                                                capture_output=True, text=True, timeout=40)
                        if ok and result.returncode:
                            raise AssertionError(result.stdout + result.stderr)
                        return json.loads(result.stdout)

                    wait(panes, "first shell")
                    first = panes()[0]
                    p = first["pane_id"]
                    herdr("pane", "run", p, "codex --no-daemon")
                    wait(lambda: len(threads()) == 1 and "Ask Codex" in screen(p), "ordinary Codex")
                    local, = threads()
                    activate = "super_agent.activate"
                    check = cli(local, activate, "--check")
                    assert (check["pane_id"], check["identity_source"]) == (p, "native_foreground_writer_lock"), check
                    second = json.loads(herdr("tab", "create", "--workspace", first["workspace_id"],
                                              "--cwd", directory, "--no-focus"))["result"]["root_pane"]
                    q = second["pane_id"]
                    herdr("pane", "run", q, "codex --remote " + shlex.quote(socket))
                    wait(lambda: len(threads()) == 2 and "Ask Codex" in screen(q), "shared Codex")
                    remote, = threads() - {local}
                    assert cli(remote, activate, "--check", ok=False)["reason"] == "native_herdr_origin_not_found"
                    # Context exported by the actual tool-side frontend, limited to Herdr keys.
                    info = json.loads(herdr("pane", "process-info", "--pane", q))["result"]["process_info"]
                    proc = Path("/proc") / str(info["foreground_process_group_id"])
                    ctx = dict(os.fsdecode(kv).split("=", 1) for kv in (proc / "environ").read_bytes().split(b"\0")
                               if kv.startswith(b"HERDR_"))
                    wrong = cli(local, activate, "--check", context=ctx, ok=False)
                    assert wrong["status"] == "activation_blocked", wrong
                    request = cli(remote, activate, "--request-pair", context=ctx)
                    assert request == cli(remote, activate, "--request-pair", context=ctx)
                    partial = {"HERDR_ENV": "1", "HERDR_PANE_ID": p}
                    assert cli(local, activate, "--check", context=partial)["pane_id"] == p
                    assert cli(local, activate, "--check", context={**partial, "HERDR_PANE_ID": q}, ok=False)["reason"] == "native_context_conflict"
                    herdr("pane", "run", q, "/status")
                    wait(lambda: remote in screen(q), "remote native Session UUID")
                    herdr("pane", "send-keys", q, "ctrl+z")
                    wait(lambda: (proc / "stat").read_text().rsplit(")", 1)[1].split()[0] == "T", "original interactive shell")
                    pairing = shlex.join([sys.executable, "-I", "-m", activate, "--pair", remote])
                    herdr("pane", "run", q, pairing + " > pair.json && fg")
                    wait(lambda: (root / "pair.json").exists() and "Ask Codex" in screen(q), "same frontend resumed")
                    assert json.loads((root / "pair.json").read_text())["message"] == request["message"]
                    assert cli(remote, activate, "--check", context=ctx, ok=False)["status"] == "activation_blocked"
                    herdr("pane", "run", p, request["message"])
                    wait(lambda: "Pairing message received" in screen(p), "wrong chat submission")
                    assert cli(remote, activate, "--check", context=ctx, ok=False)["status"] == "activation_blocked"
                    herdr("pane", "run", q, request["message"])
                    wait(lambda: "Pairing message received" in screen(q), "pair submission")
                    paired = cli(remote, activate, "--check")
                    assert (paired["pane_id"], paired["identity_source"]) == (q, "native_foreground_user_pair"), paired
                    assert cli(local, activate, "--check")["pane_id"] == p
                    assert {entry["pane_id"] for entry in panes()} == {p, q}
                    # Only new workers load this fixture's freshly installed SessionStart hook.
                    subprocess.run(["herdr", "integration", "install", "codex"], env=base, check=True, capture_output=True)
                    with patch.dict(os.environ, base, clear=True):
                        api = CodexAdapter(["codex", "app-server"])
                        try:
                            hooks = api._call("hooks/list", {"cwds": [directory]})["data"][0]["hooks"]
                        finally:
                            api.close()
                    assert len(hooks) == 1 and hooks[0]["sourcePath"] == str(home / "hooks.json")
                    with config.open("a") as output:
                        output.write(f'\n[hooks.state.{json.dumps(hooks[0]["key"])}]\n'
                                     f'trusted_hash={json.dumps(hooks[0]["currentHash"])}\n')
                    goal = root / "goal.json"
                    goal.write_text(json.dumps({"objective": "Verify attachment", "limits": {"max_watchdogs": 0}, "criteria": [
                        {"id": "report", "description": "Read the worker report"}]}))
                    owner = remote
                    binding = cli(owner, activate, "--goal-file", str(goal))
                    assert binding["status"] == "confirmed" and binding["pane_id"] == q, binding
                    def runtime(*args):
                        return cli(owner, "super_agent", "--state-dir", binding["state_dir"], *args)
                    try:
                        assert cli(owner, activate, "--check")["activation"] == "reused"
                        prompt = root / "assignment.txt"
                        prompt.write_text("Verify assignment B")
                        task = runtime("enqueue", "--role", "worker", "--request-id", "B", "--prompt-file", str(prompt))["id"]
                        def current():
                            return runtime("status")["tasks"][task]
                        wait(lambda: current()["state"] == "delivered", "worker report")
                        receipt = runtime("read-report", "--task-id", task)
                        assert receipt["report"]["summary"] == "Verified " + task, receipt
                        runtime("decide", "--task-id", task, "--decision", "accepted", "--evidence", str(goal))
                        def clean():
                            result = runtime("cleanup", "--task-id", task, "--confirm-no-background")
                            if result.get("status") in ("still_working", "exit_pending", "close_pending"):
                                return False
                            assert result.get("close") == "confirmed", result
                            return True
                        wait(clean, "worker cleanup")
                        final = current()
                        assert final["exit"] == final["archive"] == final["close"] == "confirmed"
                        assert {entry["pane_id"] for entry in panes()} == {p, q}
                    finally:
                        runtime("shutdown")
                    herdr("pane", "send-keys", q, "ctrl+d")
                    wait(lambda: not Path("/proc", str(paired["origin_pid"])).exists(), "remote exit")
                    assert cli(remote, activate, "--check", ok=False)["status"] == "activation_blocked"
                    herdr("pane", "send-keys", p, "ctrl+d")
            finally:
                shared.terminate()
                model.shutdown()
    print("Same-directory local and shared TUI attachment, dispatch, report, archive and pane cleanup passed")


if __name__ == "__main__":
    run()
