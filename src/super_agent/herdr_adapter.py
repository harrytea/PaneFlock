"""Explicit-target Herdr CLI adapter. Importing this module performs no I/O.

Receipts acknowledge CLI operations, not task completion or confirmed process
exit. Callers must track ownership and verify lifecycle state before cleanup.
"""

import json
import math
import os
import re
import shutil
import socket
import subprocess
import stat


class AdapterError(RuntimeError):
    """Failure with evidence and whether a side effect may already have happened."""

    uncertain: bool
    details: str

    def __init__(self, message, uncertain=False, details="", code=None):
        super().__init__(message)
        self.uncertain = bool(uncertain)
        self.details = str(details)
        self.code = code


def _text(value, field, allow_empty=False):
    if (not isinstance(value, str) or "\0" in value
            or (not allow_empty and not value.strip())):
        raise AdapterError("Invalid " + field, details=repr(value))
    return value


def _target(value, field):
    value = _text(value, field)
    if (value.startswith("-") or any(c.isspace() for c in value)
            or value.lower() in {"current", "focused", "recent", "latest"}):
        raise AdapterError("Explicit " + field + " required", details=repr(value))
    return value


def _timeout(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise AdapterError("timeout must be finite and positive")
    return value


def _timeout_details(exc):
    def text(value):
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
    return json.dumps({"command": exc.cmd, "timeout": exc.timeout,
                       "stdout": text(exc.stdout), "stderr": text(exc.stderr)},
                      ensure_ascii=False)


class HerdrAdapter:
    """runner accepts subprocess.run's argv and keyword arguments.

    An injected runner skips executable discovery, making offline tests fully
    independent of PATH. The environment gate still precedes every runner call.
    """

    def __init__(self, env=None, runner=None, timeout=10):
        self.env = dict(os.environ if env is None else env)
        self.runner = runner
        self.timeout = _timeout(timeout)

    def ensure_context(self):
        # MUST precede PATH discovery and all CLI calls, including status.
        if self.env.get("HERDR_ENV") != "1":
            raise AdapterError("Not in a Herdr-managed environment",
                               details="HERDR_ENV must equal '1'")

    def _run(self, args, mutation=False):
        self.ensure_context()
        binary = "herdr"
        if self.runner is None:
            binary = shutil.which("herdr", path=self.env.get("PATH", os.defpath))
            if binary is None:
                raise AdapterError("Herdr executable unavailable")
        argv = [binary, *args]
        try:
            receipt = (self.runner or subprocess.run)(
                argv, capture_output=True, text=True, timeout=self.timeout,
                check=False, env=self.env, shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterError("Herdr CLI timeout", uncertain=mutation,
                               details=_timeout_details(exc)) from exc
        except OSError as exc:
            # subprocess.run failed to launch; no CLI operation was submitted.
            raise AdapterError("Cannot launch Herdr CLI", details=str(exc)) from exc
        if receipt.returncode != 0:
            # Syntax errors (exit 2) never connect. Other mutation failures may
            # be partial (e.g. agent_not_ready after starting the process).
            try:
                error_code = json.loads(receipt.stderr).get("error", {}).get("code")
            except (ValueError, AttributeError):
                error_code = None
            # This start precondition is rejected before any process is started.
            # Other errors retain conservative partial-mutation semantics.
            busy_rejection = args[:2] == ["agent", "start"] and error_code == "agent_pane_busy"
            raise AdapterError(
                "Herdr CLI failed", uncertain=mutation and receipt.returncode != 2 and not busy_rejection,
                code=error_code,
                details=json.dumps({"argv": argv, "returncode": receipt.returncode,
                                    "stdout": receipt.stdout, "stderr": receipt.stderr},
                                   ensure_ascii=False),
            )
        return receipt.stdout

    def _json(self, args, mutation=False, envelope=True):
        raw = self._run(args, mutation)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or body.get("error") is not None:
                raise ValueError("Expected successful JSON object")
            result = body["result"] if envelope else body
            if not isinstance(result, dict):
                raise ValueError("Expected result object")
            return result
        except (ValueError, KeyError, TypeError) as exc:
            raise AdapterError("Invalid Herdr JSON receipt", uncertain=mutation,
                               details=str(raw)) from exc

    @staticmethod
    def _field(result, key, kind, mutation=False):
        value = result.get(key)
        if not isinstance(value, kind) or (kind is list and
                                          not all(isinstance(x, dict) for x in value)):
            raise AdapterError("Missing/invalid Herdr " + key, uncertain=mutation,
                               details=json.dumps(result, ensure_ascii=False))
        return value

    def instance_id(self) -> str:
        # Plain `status` is supported by the installed CLI. Do not rely on an
        # undocumented --json option; tolerate versions that return JSON too.
        raw = self._run(["status"])
        try:
            status = json.loads(raw)
        except ValueError:
            section = re.search(r"(?ms)^server:\s*\n(.*?)(?=^\S|\Z)", raw)
            if section is None:
                raise AdapterError("Unconfirmed Herdr status format", details=raw)
            fields = dict(re.findall(r"^\s+([a-z_]+):\s*(.*?)\s*$", section.group(1), re.M))
            if fields.get("status") != "running" or fields.get("endpoint_compatible") != "yes":
                raise AdapterError("Herdr instance unavailable/incompatible", details=raw)
            status = {"server": fields}
        if not isinstance(status, dict):
            raise AdapterError("Invalid Herdr status", details=raw)
        # Full status is local JSON, not the usual API result envelope.
        root = status.get("result", status)
        server = root.get("server", root) if isinstance(root, dict) else None
        if not isinstance(server, dict):
            raise AdapterError("Unconfirmed Herdr instance", details=json.dumps(status))
        if (server.get("running") is False
                or server.get("status") in {"not_running", "stopped"}
                or server.get("compatible") is False
                or server.get("endpoint_compatible") is False):
            raise AdapterError("Herdr instance unavailable/incompatible",
                               details=json.dumps(status))
        identity = next((server.get(key) for key in
                         ("instance_id", "instanceId", "socket", "socket_path")
                         if isinstance(server.get(key), str) and server[key].strip()), None)
        if identity is None:
            # Never substitute inherited env, a focused pane, or a session label.
            raise AdapterError("Unconfirmed Herdr instance identity",
                               details=json.dumps(status))
        if os.path.isabs(identity):
            try:
                info = os.stat(identity)
            except OSError as error:
                raise AdapterError("Cannot confirm Herdr listener epoch", details=str(error)) from error
            if not stat.S_ISSOCK(info.st_mode):
                raise AdapterError("Herdr status does not identify a Unix listener")
            # Socket files are replaced on restart. IDs from an older server
            # must not accidentally identify newly created user Panes.
            identity += ":" + str(info.st_dev) + ":" + str(info.st_ino) + ":" + str(info.st_ctime_ns) + ":" + str(info.st_mtime_ns)
        return socket.gethostname() + ":" + identity

    def agents(self) -> list[dict]:
        return self._field(self._json(["agent", "list"]), "agents", list)

    def tabs(self, workspace) -> list[dict]:
        return self._field(self._json(["tab", "list", "--workspace",
                                      _target(workspace, "workspace ID")]), "tabs", list)

    def panes(self, workspace) -> list[dict]:
        return self._field(self._json(["pane", "list", "--workspace",
                                      _target(workspace, "workspace ID")]), "panes", list)

    def pane_get(self, id) -> dict:
        return self._field(self._json(["pane", "get", _target(id, "pane ID")]),
                           "pane", dict)

    def process_info(self, id) -> dict:
        return self._field(self._json(["pane", "process-info", "--pane",
                                      _target(id, "pane ID")]), "process_info", dict)

    def pid_alive(self, pid) -> bool:
        """Signal zero checks existence; it never terminates a process."""
        self.ensure_context()
        if type(pid) is not int or pid <= 0:
            raise AdapterError("Invalid owned process PID")
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _created(self, result, pane_key, tab=None):
        pane = self._field(result, pane_key, dict, mutation=True)
        tab_id = tab.get("tab_id") if tab is not None else pane.get("tab_id")
        pane_id = pane.get("pane_id")
        if (not isinstance(tab_id, str) or not tab_id.strip()
                or not isinstance(pane_id, str) or not pane_id.strip()
                or (tab is not None and pane.get("tab_id", tab_id) != tab_id)):
            raise AdapterError("Creation receipt lacks consistent tab/pane IDs",
                               uncertain=True, details=json.dumps(result))
        return {**result, "tab_id": tab_id, "pane_id": pane_id}

    def create_tab(self, workspace, cwd, label, *, title=None) -> dict:
        result = self._json(["tab", "create", "--workspace",
                             _target(workspace, "workspace ID"), "--cwd",
                             _text(cwd, "cwd"), "--label", _text(label if title is None else title, "label"),
                             "--env", "SUPER_AGENT_TASK_ID=" + _text(label, "label"),
                             "--no-focus"], mutation=True)
        return self._created(result, "root_pane",
                             self._field(result, "tab", dict, mutation=True))

    def pane_layout(self, pane) -> dict:
        return self._field(self._json(["pane", "layout", "--pane", _target(pane, "pane ID")]),
                           "layout", dict)

    def split_right(self, pane, cwd, label=None) -> dict:
        return self.split_pane(pane, cwd, "right", label)

    def split_pane(self, pane, cwd, direction, label=None) -> dict:
        if direction not in ("right", "down"):
            raise AdapterError("Invalid split direction")
        args = ["pane", "split", "--pane", _target(pane, "pane ID"),
                "--direction", direction, "--cwd", _text(cwd, "cwd"), "--no-focus"]
        if label is not None:
            args += ["--env", "SUPER_AGENT_TASK_ID=" + _text(label, "label")]
        result = self._json(args, mutation=True)
        return self._created(result, "pane")

    def launch_token(self, pane_id) -> str | None:
        """Read only the confirmed shell's launch tag; never infer ownership.

        Callers may recover a pane only when this token exactly equals their
        task name. Newly appearing panes, labels and counts are not evidence.
        """
        info = self.process_info(pane_id)
        if info.get("pane_id", pane_id) != pane_id:
            return None
        shell_pid = info.get("shell_pid")
        if type(shell_pid) is not int or shell_pid <= 0:
            return None
        try:
            with open("/proc/" + str(shell_pid) + "/environ", "rb") as stream:
                entries = stream.read().split(b"\0")
            prefix = b"SUPER_AGENT_TASK_ID="
            tokens = [entry[len(prefix):].decode("utf-8") for entry in entries
                      if entry.startswith(prefix)]
            return tokens[0] if len(tokens) == 1 and tokens[0] else None
        except (OSError, UnicodeError):
            # Includes permission denial, exited shells and non-Linux hosts.
            return None

    def start_agent(self, name, pane, role) -> dict:
        if not isinstance(name, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) is None:
            raise AdapterError("Invalid live agent name", details=repr(name))
        if role not in ("worker", "reviewer", "watchdog"):
            raise AdapterError("Unknown agent role", details=repr(role))
        args = ["agent", "start", name, "--kind", "codex", "--pane",
                _target(pane, "pane ID"), "--", "--no-daemon"]
        if role != "worker":
            args += ["--ask-for-approval", "never", "--sandbox", "read-only"]
        # No model override and no default permission override for Worker.
        return self._json(args, mutation=True)

    def get_agent(self, target) -> dict:
        return self._field(self._json(["agent", "get", _target(target, "agent target")]),
                           "agent", dict)

    def prompt(self, target, text) -> dict:
        text = _text(text, "prompt")
        # Keep the documented positional grammar. Option-looking input is
        # wrapped instead of depending on a CLI-specific '--' interpretation.
        if text.startswith("-"):
            text = "Input follows:\n" + text
        return self._json(["agent", "prompt", _target(target, "agent target"), text], mutation=True)

    def read(self, target, lines=200, *, visible=False) -> str:
        if isinstance(lines, bool) or not isinstance(lines, int) or not 0 < lines <= 2**32 - 1:
            raise AdapterError("lines must be a positive u32")
        # Unlike most Herdr commands, agent read prints the actual text, not JSON.
        return self._run(["agent", "read", _target(target, "agent target"),
                          "--source", "visible" if visible else "recent-unwrapped", "--lines", str(lines)])

    def pane_transcript(self, pane_id):
        return self._run(["pane", "read", _target(pane_id, "pane ID"), "--source", "recent-unwrapped"])

    def exit_agent(self, target) -> dict:
        return self._json(["agent", "send-keys", _target(target, "agent target"),
                           "ctrl+d"], mutation=True)

    def close_pane(self, id) -> dict:
        return self._json(["pane", "close", _target(id, "pane ID")], mutation=True)

    def close_tab(self, id) -> dict:
        return self._json(["tab", "close", _target(id, "tab ID")], mutation=True)
