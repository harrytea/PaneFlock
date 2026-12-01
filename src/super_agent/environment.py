"""Check a fresh installation without launching a terminal or a model session."""

import os
import re
import shutil
import subprocess
import sys


def _output(*argv):
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, errors="replace", timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def setup_check():
    checks = []
    for name in ("herdr", "codex"):
        path = shutil.which(name)
        if not path:
            checks.append((name, False, f"Install {name} and add it to PATH."))
            continue
        version = _output(path, "--version").splitlines()
        checks.append((name, bool(version), f"{version[0]} ({path})" if version else
                       f"Could not run {path} --version."))
        if name == "herdr":
            status = _output(path, "integration", "status")
            integration = next((line for line in status.splitlines() if line.startswith("codex: ")), "")
            current = integration.startswith("codex: current")
            checks.append(("Herdr Codex hook", current, integration if current else
                           f"{integration or 'Status unavailable'}. Run: herdr integration install codex"))
        else:
            help_text = _output(path, "--help")
            missing = [cmd for cmd in ("archive", "app-server")
                       if not re.search(r"(?m)^\s*" + cmd + r"\s", help_text)]
            if "--no-daemon" not in help_text:
                missing.append("--no-daemon")
            checks.append(("Codex commands", not missing,
                           "archive, app-server, --no-daemon" if not missing else
                           "Update Codex. Missing from codex --help: " + ", ".join(missing)))
    for label, ok, detail in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {label}: {detail}")
    if all(ok for _, ok, _ in checks):
        if os.environ.get("HERDR_ENV") == "1":
            print('Start in a trusted project shell: paneflock run "your goal"')
        else:
            print('Start herdr in your project, then run: paneflock run "your goal"')
        return 0
    return 1


def _unsupported():
    print("PaneFlock requires Linux or macOS. On Windows, install and run PaneFlock, "
          "Herdr and Codex together inside WSL2.", file=sys.stderr)
    return 1


def main():
    if sys.platform not in ("linux", "darwin"):
        if sys.argv[1:] == ["--version"]:
            from importlib.metadata import version
            print(version("herdr-super-agent"))
            return 0
        return _unsupported()
    from super_agent.cli import main as cli
    return cli()


def activate_main():
    if sys.platform not in ("linux", "darwin"):
        return _unsupported()
    from super_agent.activate import main as activate
    return activate()
