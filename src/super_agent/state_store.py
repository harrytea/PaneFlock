"""Single-writer JSON ledger. No model, Herdr, or Codex side effects."""

import copy
import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
import tempfile
import errno


def initial_state():
    return {
        "schema_version": 1, "revision": 0, "binding": None, "goal": None,
        "limits": {}, "tasks": {}, "events": [], "effects": {},
        "acked_seq": 0, "paused": False, "stopped": False,
        "created_at": None, "watchdog_triggers": [],
    }


class StateStore:
    def __init__(self, path):
        self.root = Path(path).expanduser().resolve()
        package = Path(__file__).resolve().parent
        if self.root == package or package in self.root.parents:
            raise ValueError("Runtime state must not be stored inside the installed package")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("Runtime state directory must be owned by this user and not group/world writable")
        self.path = self.root / "state.json"
        self.lock_path = self.root / "state.lock"

    @contextmanager
    def _lock(self):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        acquired = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as error:
                if error.errno in (errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP):
                    raise ValueError("State filesystem does not support flock; choose a local XDG_STATE_HOME or --state-dir. Locking is never disabled as a fallback.") from error
                raise
            acquired = True
            yield
        finally:
            if acquired:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _read(self):
        if self.path.is_symlink():
            raise ValueError("Refusing a symlink ledger")
        if not self.path.exists():
            return initial_state()
        with self.path.open(encoding="utf-8") as stream:
            data = json.load(stream)
        if data.get("schema_version") != 1 or not isinstance(data.get("tasks"), dict):
            raise ValueError("Unsupported or invalid ledger; refusing to overwrite")
        return data

    def _write(self, data):
        encoded = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        fd, name = tempfile.mkstemp(prefix=".state-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            directory = os.open(self.root, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def snapshot(self):
        with self._lock():
            return copy.deepcopy(self._read())

    @contextmanager
    def transaction(self):
        with self._lock():
            data = self._read()
            revision = data["revision"]
            yield data
            data["revision"] = revision + 1
            self._write(data)

    def save_report(self, task_id, text):
        directory = self.root / "reports"
        if directory.is_symlink():
            raise ValueError("Refusing a symlink report directory")
        directory.mkdir(mode=0o700, exist_ok=True)
        # Task IDs are UUIDs issued by the runtime, never arbitrary paths.
        import uuid
        uuid.UUID(task_id)
        target = directory / (task_id + ".txt")
        fd, name = tempfile.mkstemp(prefix=".report-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, target)
            directory_fd = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(name):
                os.unlink(name)
        return str(target)
