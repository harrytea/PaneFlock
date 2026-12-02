"""Linux evidence for a fresh interactive Codex frontend in an existing pane."""

import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile
import uuid


CONTEXT_KEYS = ("HERDR_ENV", "HERDR_SOCKET_PATH", "HERDR_WORKSPACE_ID",
                "HERDR_TAB_ID", "HERDR_PANE_ID", "HERDR_BIN_PATH",
                "HERDR_CONFIG_PATH", "HERDR_SESSION")
REQUIRED_KEYS = CONTEXT_KEYS[:5]


def process_stamp(path):
    # comm may contain spaces and parentheses; starttime is field 22.
    return (path / "stat").read_text().rsplit(")", 1)[1].split()[19]


def _option_end(argv, index):
    # Options/config strings before the command are not command names.
    options = {"-c", "--config", "--remote", "--model", "-m", "--profile", "-p",
               "--sandbox", "-s", "--ask-for-approval", "-a", "--cd", "-C",
               "--add-dir", "--enable", "--disable", "--image", "-i",
               "--remote-auth-token-env", "--local-provider"}
    flags = {"--approve-for-me", "--no-alt-screen", "--no-daemon", "--search", "--full-auto",
             "--strict-config", "--worktree", "--oss", "--dangerously-bypass-approvals-and-sandbox",
             "--dangerously-bypass-hook-trust"}

    option = argv[index]
    if option in options and index + 1 < len(argv):
        return index + 2
    if ("=" in option and option.split("=", 1)[0] in options) or option in flags:
        return index + 1
    return None


def _first_positional(argv):
    if not argv or Path(argv[0]).name != "codex":
        return None
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        i = _option_end(argv, i)
        if i is None:
            return None
    return i


def fresh_tui(argv):
    return bool(argv) and _first_positional(argv) == len(argv)


def resumed_uuid(argv):
    i = _first_positional(argv)
    if i is None:
        return None
    if i >= len(argv) or argv[i] != "resume":
        return None
    i += 1
    selected = None
    prompt_seen = False
    while i < len(argv):
        arg = argv[i]
        if arg.startswith("-"):
            i = _option_end(argv, i)
            if i is None:
                return None  # Reject --last/--all/-- and unfamiliar selection.
            continue
        if selected is None:
            # SESSION_ID is the first positional, never a prompt or option value.
            try:
                selected = str(uuid.UUID(arg))
            except ValueError:
                return None
        elif prompt_seen:
            return None
        else:
            prompt_seen = True
            try:
                uuid.UUID(arg)
            except ValueError:
                pass
            else:
                return None  # Ambiguous extra UUID, even after explicit ID.
        i += 1
    return selected


def current_home():
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser().resolve()


def native_frontend(proc):
    if proc.stat().st_uid != os.getuid() or Path(os.readlink(proc / "exe")).name != "codex":
        return None
    start = process_stamp(proc)
    argv = [os.fsdecode(v) for v in (proc / "cmdline").read_bytes().split(b"\0") if v]
    resume = resumed_uuid(argv)
    if not resume and not fresh_tui(argv):
        return None
    env = dict(os.fsdecode(v).split("=", 1) for v in
               (proc / "environ").read_bytes().split(b"\0") if b"=" in v)
    context = {k: env[k] for k in CONTEXT_KEYS if k in env}
    home = Path(env.get("CODEX_HOME", str(Path(env.get("HOME", str(Path.home()))) / ".codex"))).expanduser().resolve()
    if (context.get("HERDR_ENV") != "1" or not all(context.get(k) for k in REQUIRED_KEYS)
            or home != current_home() or start != process_stamp(proc)):
        return None
    return start, resume, context


def writer_identity(proc, home, thread_id):
    """Accept a single thread writer held by this process, never a daemon's lock."""
    directory = home / "thread-writer-locks"
    target = directory / (str(uuid.UUID(thread_id)) + ".lock")
    try:
        file = target.lstat()
        if (directory.is_symlink() or file.st_uid != os.getuid()
                or not stat.S_ISREG(file.st_mode)):
            return None
        matches = []
        for fd in (proc / "fd").iterdir():
            try:
                name = Path(os.readlink(fd))
            except FileNotFoundError:
                continue
            if name.parent != directory or name.name == ".coordination.lock":
                continue
            # A second thread in the same frontend makes this evidence ambiguous.
            if name != target:
                return None
            for line in (proc / "fdinfo" / fd.name).read_text().splitlines():
                fields = line.split()
                if (len(fields) == 9 and fields[0] == "lock:" and
                        fields[2:6] == ["FLOCK", "ADVISORY", "WRITE", proc.name] and
                        fields[7:] == ["0", "EOF"]):
                    major, minor, inode = fields[6].split(":")
                    if (os.makedev(int(major, 16), int(minor, 16)), int(inode)) == (file.st_dev, file.st_ino):
                        matches.append((file.st_dev, file.st_ino))
        if len(matches) == 1:
            return {"kind": "writer_lock", "device": file.st_dev, "inode": file.st_ino}
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        pass
    return None


def _pair_dir(home):
    return home / "paneflock-pairings"


def _pair_stamp(proc, start):
    return {"pid": int(proc.name), "start_time": start,
            "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}


def _history_marker(home, record):
    # Codex records user submissions with their session UUID. Search only a
    # bounded window appended since the user authorized pairing at the terminal.
    path = home / "history.jsonl"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as history:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        prior = record["history"]
        if prior and prior[:2] != [info.st_dev, info.st_ino]:
            return None
        history.seek(prior[2] if prior else 0)
        for line in history.read(256 * 1024).splitlines():
            try:
                item = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(item, dict) and item.get("text") == record["message"]:
                if item.get("session_id") == record["thread_id"]:
                    return {"device": info.st_dev, "inode": info.st_ino, "message": record["message"]}
    return None


def _writer_file(home, thread_id):
    directory = home / "thread-writer-locks"
    info = (directory / (str(uuid.UUID(thread_id)) + ".lock")).lstat()
    if directory.is_symlink() or info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
        raise ValueError("unsafe_codex_writer_file")
    return [info.st_dev, info.st_ino, info.st_ctime_ns]


def paired_identity(proc, home, thread_id, start):
    directory = _pair_dir(home)
    receipt = directory / f"{proc.name}-{thread_id}"
    try:
        for entry, kind in ((directory, stat.S_ISDIR), (receipt, stat.S_ISREG)):
            info = entry.lstat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077 or not kind(info.st_mode):
                return None
        record = json.loads(receipt.read_text())
        expected = {**_pair_stamp(proc, start), "thread_id": thread_id}
        if all(record.get(k) == v for k, v in expected.items()) and record["writer"] == _writer_file(home, thread_id):
            marker = _history_marker(home, record)
            if marker:
                return {"kind": "user_pair", "writer": record["writer"], **expected, **marker}
    except FileNotFoundError:
        pass
    return None


def pair_frontend(thread_id, herdr, *, stopped):
    thread_id = str(uuid.UUID(thread_id))
    if not Path("/proc/self/fdinfo").is_dir():
        raise ValueError("pair_requires_linux_procfs")
    herdr.ensure_context()
    context = {k: os.environ[k] for k in CONTEXT_KEYS if k in os.environ}
    endpoint = Path(context.get("HERDR_SOCKET_PATH", ""))
    if not endpoint.is_absolute() or endpoint.is_symlink():
        raise ValueError("native_endpoint_unverified")
    endpoint_info = endpoint.stat()
    if not stat.S_ISSOCK(endpoint_info.st_mode) or endpoint_info.st_uid != os.getuid():
        raise ValueError("native_endpoint_unverified")
    pane_id = context.get("HERDR_PANE_ID")
    pane = herdr.pane_get(pane_id)
    for field, key in (("pane_id", "HERDR_PANE_ID"), ("tab_id", "HERDR_TAB_ID"),
                       ("workspace_id", "HERDR_WORKSPACE_ID")):
        if not context.get(key) or pane.get(field) != context[key]:
            raise ValueError("pair_shell_pane_mismatch")
    if stopped and (not os.isatty(0) or os.tcgetpgrp(0) != os.getpgrp()
                    or os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID")):
        raise ValueError("pair_requires_original_interactive_shell")
    home = current_home()

    def candidate():
        info = herdr.process_info(pane_id)
        shell = info.get("shell_pid")
        if info.get("pane_id") != pane_id or type(shell) is not int:
            raise ValueError("pair_shell_pane_mismatch")
        if stopped:
            if os.getppid() != shell:
                raise ValueError("pair_requires_original_interactive_shell")
            pids = Path(f"/proc/{shell}/task/{shell}/children").read_text().split()
        else:
            from super_agent.native_identity import _session
            agent = herdr.get_agent(pane_id)
            if agent.get("agent") != "codex" or agent.get("pane_id") != pane_id or _session(agent) not in (None, thread_id):
                raise ValueError("pair_caller_session_mismatch")
            pids = [str(p["pid"]) for p in info.get("foreground_processes", [])
                    if p.get("pid") == info.get("foreground_process_group_id") and p["pid"] != shell]
        found = []
        for pid in pids:
            proc = Path("/proc") / pid
            try:
                status = (proc / "stat").read_text().rsplit(")", 1)[1].split()
                if status[2] != pid or (stopped and (status[0] != "T" or int(status[4]) != os.fstat(0).st_rdev)):
                    continue
                frontend = native_frontend(proc)
                if frontend:
                    start, resume, native_context = frontend
                    if not resume and all(native_context.get(k) == v for k, v in context.items()):
                        found.append((proc, start))
            except (FileNotFoundError, ProcessLookupError):
                continue
        if len(found) != 1:
            raise ValueError("pair_requires_one_matching_codex_on_this_terminal")
        return found[0]

    proc, start = candidate()
    directory = _pair_dir(home)
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe_pairing_directory")
    receipt = directory / f"{proc.name}-{thread_id}"
    try:
        writer = _writer_file(home, thread_id)
    except FileNotFoundError:
        raise ValueError("pair_requires_loaded_thread_in_same_codex_home") from None
    stamp = {**_pair_stamp(proc, start), "thread_id": thread_id, "writer": writer}
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            history = (home / "history.jsonl").lstat()
            if not stat.S_ISREG(history.st_mode) or history.st_uid != os.getuid():
                raise ValueError("unsafe_codex_history")
            cursor = [history.st_dev, history.st_ino, history.st_size]
        except FileNotFoundError:
            cursor = None
        try:
            record = json.loads(receipt.read_text())
        except FileNotFoundError:
            record = {}
        compatible = all(record.get(k) == v for k, v in stamp.items())
        prior = record.get("history")
        in_window = (prior == cursor or (cursor and (not prior or cursor[:2] == prior[:2])
                                        and 0 <= cursor[2] - (prior[2] if prior else 0) < 256 * 1024))
        if candidate() != (proc, start) or process_stamp(proc) != start:
            raise ValueError("pair_frontend_changed")
        if not compatible or not (in_window or _history_marker(home, record)):
            record = {**stamp, "history": cursor, "message": "Connect PaneFlock " + secrets.token_hex(12)
                      + " and run super-agent-activate --check"}
            with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as pending:
                name = Path(pending.name)
                try:
                    json.dump(record, pending)
                    pending.flush()
                    os.replace(name, receipt)
                finally:
                    name.unlink(missing_ok=True)
    finally:
        os.close(lock)
    return {"status": "awaiting_pair_message", "thread_id": thread_id, "pane_id": pane_id,
            "message": record["message"], "hint": ("Copy message, run fg, then submit it in the original Codex chat."
            if stopped else "Submit message as a new user message in this Codex chat.")}


def verify_pair_message(herdr, pane_id, identity):
    proof = identity.get("native_origin", {}).get("proof", {})
    if proof.get("kind") == "user_pair":
        # A genuine user-history record plus the same submitted prompt in the
        # pinned live foreground pane cross-check both ends of the pairing.
        expected = "› " + proof["message"]
        if not any(line.strip() == expected for line in herdr.pane_transcript(pane_id).splitlines()):
            raise ValueError("pair_message_not_visible_in_original_codex")
