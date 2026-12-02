"""Drive two user turns in an actual Codex TUI and a private Herdr workspace."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from unittest.mock import patch

# Direct execution with -I omits the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from codex_roundtrip import ResponsesFixture
from herdr_panes import private_herdr
from super_agent.codex_adapter import CodexAdapter


class DispatchFixture(ResponsesFixture):
    def respond(self, request):
        items = request["input"]
        user = next(i for i in reversed(range(len(items))) if items[i].get("role") == "user")
        prompt = "\n".join(p["text"] for p in items[user]["content"] if "text" in p)
        token = uuid.uuid4().hex
        def reply(text):
            return {"type": "message", "id": "msg_" + token, "role": "assistant",
                    "content": [{"type": "output_text", "text": text}]}
        def call(name, **arguments):
            return {"type": "function_call", "id": "fc_" + token, "call_id": "call_" + token,
                    "namespace": "mcp__paneflock_chat", "name": name, "arguments": json.dumps(arguments)}
        if prompt.startswith("Generate a concise, single-line task title"):
            return reply("Verify fixture task")
        if prompt.startswith("Session identity handshake only."):
            return reply(prompt.split("Reply exactly ", 1)[1].split(".", 1)[0])
        if "SA_RESULT_BEGIN:" in prompt:
            head, body = prompt.split("SA_RESULT_BEGIN:", 1)
            nonce, template = body.splitlines()[:2]
            report = json.loads(template)
            if "assignment A" in head:
                self.server.a_running.set()
                assert self.server.release_a.wait(120), "A timed out waiting for B"
            else:
                assert self.server.release_b.wait(120), "B timed out"
            report.update(status="complete", verdict="PASS", summary="Verified " + report["task_id"])
            return reply("SA_RESULT_BEGIN:" + nonce + "\n" + json.dumps(report) + "\nSA_RESULT_END:" + nonce)
        assert not {"exec_command", "apply_patch", "spawn_agent"} & {t.get("name") for t in request["tools"]}
        outputs = [i for i in items[user + 1:] if i.get("type") == "function_call_output"]
        if outputs:
            value = outputs[-1]["output"]
            if isinstance(value, str) and not value.startswith(("{", "[")):
                raise AssertionError((prompt, outputs[-1], list(i.get("type") for i in items[user:])))
            parts = json.loads(value) if isinstance(value, str) else value
            if isinstance(parts, list):
                parts = json.loads(parts[-1]["text"])
            if "sha256" in parts:
                assert parts["report"]["summary"] == "Verified " + parts["task_id"]
                return call("settle_task", task_id=parts["task_id"], report_sha256=parts["sha256"],
                            decision="accepted", clean_up=True)
            assert parts.get("id"), parts
            return reply("Receipt " + parts["request_id"] + " " + parts["state"])
        if prompt == "Discuss while the workers run":
            self.server.discussing.set()
            assert self.server.finish_discussion.wait(120), "discussion timed out"
            return reply("Discussion complete")
        if "PaneFlock task event" in prompt:
            event = json.loads(prompt[prompt.index("{"):])
            assert event["kind"] == "task.delivered", event
            return call("read_report", task_id=event["task_id"])
        name = "A" if "Dispatch A" in prompt else "B"
        return call("dispatch_task", request_id=name, assignment="Verify assignment " + name)


def run():
    with tempfile.TemporaryDirectory(prefix="pf-dispatch-", dir="/tmp") as folder, ThreadingHTTPServer(
            ("127.0.0.1", 0), DispatchFixture) as model:
        root = Path(folder).resolve()
        folder = str(root)
        model.a_running, model.release_a = threading.Event(), threading.Event()
        model.release_b = threading.Event()
        model.discussing, model.finish_discussion = threading.Event(), threading.Event()
        threading.Thread(target=model.serve_forever, daemon=True).start()
        home = root / ".codex"
        home.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": folder, "CODEX_HOME": str(home), "NO_PROXY": "127.0.0.1"}
        subprocess.run(["herdr", "integration", "install", "codex"], env=env, check=True, capture_output=True)
        with patch.dict(os.environ, env, clear=True):
            config = CodexAdapter(["codex", "app-server"])
            try:
                hooks = config._call("hooks/list", {"cwds": [folder]})["data"][0]["hooks"]
            finally:
                config.close()
        # Only the integration freshly installed in this fixture's disposable HOME.
        assert len(hooks) == 1 and hooks[0]["sourcePath"] == str(home / "hooks.json")
        cfg = home / "config.toml"
        cfg.write_text('check_for_update_on_startup=false\nmodel="fixture"\nmodel_provider="fixture"\n' + cfg.read_text() +
                       '\n[model_providers.fixture]\nname="fixture"\nwire_api="responses"\n' +
                       f'base_url="http://127.0.0.1:{model.server_port}/v1"\n' +
                       f'[projects.{json.dumps(folder)}]\ntrust_level="trusted"\n' +
                       f'[hooks.state.{json.dumps(hooks[0]["key"])}]\ntrusted_hash={json.dumps(hooks[0]["currentHash"])}\n')
        with private_herdr(root, "/bin/bash", env) as (env, master):
            def herdr(*args):
                return subprocess.check_output(["herdr", "--session", "pf-check", *args], env=env, cwd=root, text=True, timeout=5)
            def panes():
                return json.loads(herdr("pane", "list"))["result"]["panes"]
            def tasks():
                ledger = root / "state/state.json"
                if not ledger.exists():
                    return {}
                return {t["request_id"]: t for t in json.loads(ledger.read_text())["tasks"].values()}
            def wait(test, label, seconds=60):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    try:
                        os.read(master, 65536)
                    except BlockingIOError:
                        pass
                    if test():
                        return
                    time.sleep(.15)
                status = [(t["request_id"], t["state"], t["errors"][-1:]) for t in tasks().values()]
                ui = [herdr("pane", "read", p["pane_id"], "--source", "visible") for p in panes()]
                raise AssertionError(f"{label}: {status} {ui}")
            wait(panes, "initial shell")
            main = panes()[0]["pane_id"]
            cmd = shlex.join([sys.executable, "-I", "-m", "super_agent", "--state-dir", str(root / "state"), "run"])
            herdr("pane", "run", main, cmd)
            screen = lambda: herdr("pane", "read", main, "--source", "recent-unwrapped")
            try:
                wait(lambda: "Ask Codex" in screen(), "dispatcher ready")
                herdr("pane", "run", main, "Dispatch A")
                wait(lambda: "Receipt A queued" in screen() and model.a_running.is_set(), "A running after receipt")
                herdr("pane", "run", main, "Dispatch B")
                wait(lambda: "Receipt B queued" in screen(), "B receipt while A running")
                herdr("pane", "run", main, "Discuss while the workers run")
                wait(model.discussing.is_set, "lead taking a conversational question")
                model.release_b.set()
                wait(lambda: tasks().get("B", {}).get("state") == "delivered", "B report during active user turn")
                state = json.loads((root / "state/state.json").read_text())
                assert not any(k.startswith("router:") for k in state["effects"]), state["effects"]
                model.finish_discussion.set()
                wait(lambda: tasks().get("B", {}).get("close") == "confirmed", "B delivered and cleaned")
                assert tasks()["A"]["close"] == "pending"
                model.release_a.set()
                wait(lambda: tasks()["A"]["close"] == "confirmed", "A delivered and cleaned")
                wait(lambda: "Receipt A accepted" in screen() and "Receipt B accepted" in screen(),
                     "both completion turns visible in the lead")
                for task in tasks().values():
                    assert task["state"] == "accepted" and task["report_consumed"]
                    assert task["exit"] == task["archive"] == task["close"] == "confirmed"
                assert [p["pane_id"] for p in panes()] == [main]
                print("A running, B dispatched and accepted first, then A accepted; both sessions archived and panes closed")
            finally:
                model.release_a.set()
                model.release_b.set()
                model.finish_discussion.set()
                herdr("pane", "send-keys", main, "ctrl+d")
                wait(lambda: not (root / "state/bridge.json").exists(), "lead exited", seconds=12)
                model.shutdown()


if __name__ == "__main__":
    run()
