"""Exercise the real pane adapter in a temporary, separately owned Herdr server."""

from contextlib import contextmanager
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
from super_agent.runtime import grid_split


def probe(root):
    backend = HerdrAdapter()
    backend.ensure_context()
    if root not in Path(os.environ["HERDR_SOCKET_PATH"]).resolve().parents:
        raise RuntimeError("Unexpected Herdr instance")
    pane = backend._json(["pane", "current", "--current"])["pane"]
    workspace = pane["workspace_id"]
    first = backend.create_tab(workspace, str(root), "pf-first", title="Tasks-fixture")
    owned = [first["pane_id"]]
    assert first["tab_id"] != pane["tab_id"]

    def check_grid(columns, rows):
        layout = backend.pane_layout(owned[0])
        assert layout["tab_id"] == first["tab_id"]
        assert {p["pane_id"] for p in layout["panes"]} == set(owned)
        rects = [p["rect"] for p in layout["panes"]]
        assert len({r["x"] for r in rects}) == columns, rects
        assert len({r["y"] for r in rects}) == rows, rects
        for axis in ("width", "height"):
            sizes = [r[axis] for r in rects]
            assert max(sizes) - min(sizes) <= 1, rects
        tabs = backend.tabs(workspace)
        assert {t["tab_id"] for t in tabs} == {first["tab_id"], pane["tab_id"]}
        assert [t["tab_id"] for t in tabs if t["focused"]] == [pane["tab_id"]]
        assert [p["pane_id"] for p in backend.panes(workspace) if p["tab_id"] == pane["tab_id"]] == [pane["pane_id"]]

    def add(label):
        target, direction = grid_split(backend.pane_layout(owned[0]), owned)
        child = backend.split_pane(target, str(root), direction, label=label)
        assert child["tab_id"] == first["tab_id"] and child["pane_id"] not in owned
        owned.append(child["pane_id"])

    check_grid(1, 1)
    for index in range(2, 9):
        add(f"pf-{index}")
        if index in (2, 4, 8):
            columns = {2: 2, 4: 2, 8: 4}[index]
            check_grid(columns, index // columns)
    backend.close_pane(owned.pop(3))
    add("pf-replacement")
    check_grid(4, 2)
    for child in reversed(owned):
        backend.close_pane(child)
    assert [t["tab_id"] for t in backend.tabs(workspace)] == [pane["tab_id"]]
    assert [p["pane_id"] for p in backend.panes(workspace)] == [pane["pane_id"]]


@contextmanager
def private_herdr(root, shell, extra_env=None):
    config = root / "config/herdr/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'onboarding = false\n[terminal]\ndefault_shell = {json.dumps(str(shell))}\n')
    env = {**(extra_env or {}), "PATH": os.environ["PATH"], "HOME": str(root), "XDG_CONFIG_HOME": str(root / "config"),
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
            yield env, master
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


def run():
    with tempfile.TemporaryDirectory(prefix="pf-h-", dir="/tmp") as folder:
        root = Path(folder).resolve()
        shell = root / "shell"
        probe_cmd = shlex.join([sys.executable, "-I", str(Path(__file__).resolve()), str(root)])
        shell.write_text('#!/bin/sh\nif [ -z "${SUPER_AGENT_TASK_ID:-}" ]; then\n'
                         f'  {probe_cmd}\nfi\nexec /bin/sh -i\n')
        shell.chmod(0o700)
        with private_herdr(root, shell) as (_, master):
            deadline = time.monotonic() + 30
            while not (root / "result").is_file():
                if time.monotonic() > deadline:
                    raise RuntimeError("Private Herdr pane probe did not finish")
                try:
                    os.read(master, 65536)
                except BlockingIOError:
                    pass
                time.sleep(.1)
            result = (root / "result").read_text()
            if result != "ok":
                raise AssertionError(result)
            print("Herdr task grids 1×1, 2×1, 2×2, 4×2, slot refill, focus and cleanup passed")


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
