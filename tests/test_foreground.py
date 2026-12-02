import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import Mock

from super_agent.foreground import _history_marker, fresh_tui, resumed_uuid, verify_pair_message, writer_identity


class ForegroundTests(unittest.TestCase):
    def test_only_interactive_argv_can_identify_a_fresh_tui(self):
        sid = str(uuid.uuid4())
        self.assertTrue(fresh_tui(["codex", "--remote", "unix://", "-c", 'model="test"']))
        for argv in (["codex", "app-server"], ["codex", "exec", sid], ["codex", "resume", "--last"],
                     ["codex", "--unknown"], ["codex", "--model"], ["other"]):
            self.assertFalse(fresh_tui(argv))
        self.assertEqual(resumed_uuid(["codex", "--no-daemon", "resume", sid]), sid)

    @unittest.skipUnless(Path("/proc/self/fdinfo").is_dir(), "requires Linux flock metadata")
    def test_one_exclusive_kernel_writer_and_no_competing_thread(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            locks = home / "thread-writer-locks"
            locks.mkdir()
            proc = Path("/proc") / str(os.getpid())
            sid = str(uuid.uuid4())
            lock = locks / (sid + ".lock")
            with lock.open("w") as fd:
                self.assertIsNone(writer_identity(proc, home, sid))
                fcntl.flock(fd, fcntl.LOCK_EX)
                self.assertEqual(writer_identity(proc, home, sid)["inode"], lock.stat().st_ino)
                self.assertIsNone(writer_identity(proc, home, str(uuid.uuid4())))
                with (locks / (str(uuid.uuid4()) + ".lock")).open("w") as second:
                    fcntl.flock(second, fcntl.LOCK_EX)
                    self.assertIsNone(writer_identity(proc, home, sid))
                lock.unlink()
                lock.touch()
                self.assertIsNone(writer_identity(proc, home, sid))
                fcntl.flock(fd, fcntl.LOCK_UN)
                self.assertIsNone(writer_identity(proc, home, sid))

    def test_pair_checks_fresh_native_user_input_and_exact_pane_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            history = home / "history.jsonl"
            sid = str(uuid.uuid4())
            row = {"session_id": sid, "text": "Connect PaneFlock test"}
            history.write_text(json.dumps(row) + "\n")
            info = history.stat()
            record = {"history": [info.st_dev, info.st_ino, info.st_size],
                      "message": row["text"], "thread_id": sid}
            self.assertIsNone(_history_marker(home, record))
            with history.open("a") as output:
                output.write(json.dumps({**row, "session_id": str(uuid.uuid4())}) + "\n")
            self.assertIsNone(_history_marker(home, record))
            history.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n")
            self.assertEqual(_history_marker(home, record)["inode"], info.st_ino)
            backend = Mock()
            identity = {"native_origin": {"proof": {"kind": "user_pair", "message": row["text"]}}}
            backend.pane_transcript.return_value = json.dumps(record)
            with self.assertRaisesRegex(ValueError, "not_visible"):
                verify_pair_message(backend, "pane", identity)
            backend.pane_transcript.return_value = "› " + row["text"]
            verify_pair_message(backend, "pane", identity)
            backend.pane_transcript.assert_called_with("pane")
