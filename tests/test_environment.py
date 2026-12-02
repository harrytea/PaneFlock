import contextlib
import io
import unittest
from unittest.mock import patch

from super_agent.environment import setup_check


class SetupTests(unittest.TestCase):
    def check(self, *, hook="current (v10)", codex_help=None):
        outputs = {("--version",): "0.1",
                   ("integration", "status"): f"claude: current\ncodex: {hook}\n",
                   ("--help",): "--no-daemon --remote\nCommands:\n  archive  Archive\n  app-server  Start"
                   if codex_help is None else codex_help}
        stream = io.StringIO()
        with patch("super_agent.environment.shutil.which", side_effect=lambda name: "/bin/" + name), \
                patch("super_agent.environment._output", side_effect=lambda _, *args: outputs[args]), \
                contextlib.redirect_stdout(stream):
            code = setup_check()
        return code, stream.getvalue()

    def test_missing_hook_gives_install_command(self):
        code, message = self.check(hook="not installed")
        self.assertEqual(code, 1)
        self.assertIn("herdr integration install codex", message)

    def test_unsupported_codex_reports_exact_missing_command(self):
        code, message = self.check(codex_help="--no-daemon\n  app-server  Start")
        self.assertEqual(code, 1)
        self.assertIn("Missing from codex --help: archive", message)

    def test_clean_machine_can_check_before_opening_herdr(self):
        with patch.dict("os.environ", {}, clear=True):
            code, message = self.check()
        self.assertEqual(code, 0)
        self.assertIn("Start herdr", message)
