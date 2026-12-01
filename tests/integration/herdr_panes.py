"""Exercise the real pane adapter in a temporary, separately owned Herdr server."""

import fcntl
import json
import os
from pathlib import Path
import pty
import shlex
import struct
import subprocess
import sys
import tempfile
import termios
import time
import traceback

from super_agent.herdr_adapter import HerdrAdapter


def probe(root):
    backend = HerdrAdapter()
    backend.ensure_context()
    if root not in Path(os.environ["HERDR_SOCKET_PATH"]).resolve().parents:
        raise RuntimeError("Unexpected Herdr instance")
    pane = backend._json(["pane", "current", "--current"])["pane"]
    child = backend.split_right(pane["pane_id"], str(root), label="pf-check")
    if child["pane_id"] == pane["pane_id"] or child["tab_id"] != pane["tab_id"]:
        raise AssertionError("Split did not create a sibling in the original tab")
    backend.close_pane(child["pane_id"])
    remaining = {p["pane_id"] for p in backend.panes(pane["workspace_id"])}
    if pane["pane_id"] not in remaining or child["pane_id"] in remaining:
        raise AssertionError("The wrong pane survived cleanup")


def run():
    with tempfile.TemporaryDirectory(prefix="pf-h-", dir="/tmp") as folder:
        root = Path(folder).resolve()
        shell = root / "shell"
        probe_cmd = shlex.join([sys.executable, "-I", str(Path(__file__).resolve()), str(root)])
        shell.write_text('#!/bin/sh\nif [ -z "${SUPER_AGENT_TASK_ID:-}" ]; then\n'
                         f'  {probe_cmd}\nfi\nexec /bin/sh -i\n')
        shell.chmod(0o700)
        config = root / "config/herdr/config.toml"
        config.parent.mkdir(parents=True)
        config.write_text(f'onboarding = false\n[terminal]\ndefault_shell = {json.dumps(str(shell))}\n')
        env = {"PATH": os.environ["PATH"], "HOME": folder, "XDG_CONFIG_HOME": str(root / "config"),
               "HERDR_CONFIG_PATH": str(config), "TERM": "xterm-256color", "SHELL": "/bin/sh"}
        name = "pf-check"
        # Own the headless process directly, so teardown never signals a pre-existing server.
        with subprocess.Popen(["herdr", "--session", name, "server"], cwd=root, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
            client = None
            master, slave = pty.openpty()
            try:
                deadline = time.monotonic() + 30
                while not list(root.rglob("herdr.sock")):
                    if server.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError("Private Herdr server did not start")
                    time.sleep(.1)
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 48, 180, 0, 0))
                client = subprocess.Popen(["herdr", "--session", name], cwd=root, env=env,
                                          stdin=slave, stdout=slave, stderr=slave)
                os.set_blocking(master, False)
                while not (root / "result").is_file():
                    if time.monotonic() > deadline or client.poll() is not None:
                        raise RuntimeError("Private Herdr pane probe did not finish")
                    try:
                        os.read(master, 65536)
                    except BlockingIOError:
                        pass
                    time.sleep(.1)
                result = (root / "result").read_text()
                if result != "ok":
                    raise AssertionError(result)
                print("Real Herdr split and cleanup preserved the original pane")
            finally:
                # The server and client share the private config, name and socket tree above.
                try:
                    subprocess.run(["herdr", "--session", name, "server", "stop"], cwd=root,
                                   env=env, capture_output=True, timeout=5)
                finally:
                    for child in (server, client):
                        if child is not None:
                            try:
                                child.wait(timeout=4)
                            except subprocess.TimeoutExpired:
                                child.kill()
                                child.wait(timeout=4)
                    os.close(master)
                    os.close(slave)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        run()
    else:
        directory = Path(sys.argv[1])
        try:
            probe(directory)
            result = "ok"
        except Exception:
            result = traceback.format_exc()
        pending = directory / "result.tmp"
        pending.write_text(result)
        pending.replace(directory / "result")
