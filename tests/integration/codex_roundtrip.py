"""Exercise the installed Codex CLI and PaneFlock adapters using a loopback model fixture."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
from unittest.mock import patch

from super_agent.codex_adapter import archive_cli, read_final_message
from super_agent.launch import ROUTING, chat_config


ANSWER = "PaneFlock loopback receipt"


class ResponsesFixture(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        self.server.developer_text = "\n".join(
            part.get("text", "") for message in request["input"] if message.get("role") == "developer"
            for part in message.get("content", []) if isinstance(part, dict))

        item = {"id": "msg_fixture", "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": ANSWER}]}
        response = {"id": "resp_fixture", "object": "response", "status": "completed", "output": [item]}
        events = [
            {"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
            {"type": "response.output_item.added", "output_index": 0, "item": {**item, "content": []}},
            {"type": "response.output_text.delta", "item_id": item["id"], "output_index": 0,
             "content_index": 0, "delta": ANSWER},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": response},
        ]
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


def run():
    with tempfile.TemporaryDirectory(prefix="pf-codex-") as folder, ThreadingHTTPServer(
            ("127.0.0.1", 0), ResponsesFixture) as server:
        home = Path(folder)
        codex_home = home / ".codex"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            'developer_instructions = "Preserve the original fixture instructions."\n'
            'model = "fixture"\nmodel_provider = "fixture"\n'
            '[model_providers.fixture]\nname = "local fixture"\nwire_api = "responses"\n'
            f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n', encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"PATH": os.environ["PATH"], "HOME": folder,
                                        "CODEX_HOME": str(codex_home), "NO_PROXY": "127.0.0.1"}, clear=True):
                with chat_config("codex", home) as options:
                    result = subprocess.run(["codex", *options, "exec", "--json", "--sandbox", "read-only",
                                             "--skip-git-repo-check", "Reply with the fixture receipt."],
                                            cwd=folder, capture_output=True, text=True, timeout=75)
                if result.returncode:
                    raise RuntimeError(result.stderr + result.stdout)
                if ROUTING not in server.developer_text or "Preserve the original fixture instructions." not in server.developer_text:
                    raise AssertionError("Missing routing or user configuration in the first model request")
                events = [json.loads(line) for line in result.stdout.splitlines()]
                ids = [e["thread_id"] for e in events if e["type"] == "thread.started"]
                if len(ids) != 1 or read_final_message(ids[0]) != ANSWER:
                    raise AssertionError("Codex did not persist the expected final message")
                receipt = archive_cli(ids[0])
                if receipt["returncode"] or receipt["thread_id"] != ids[0]:
                    raise AssertionError("Archive receipt mismatch")
                print("Codex exec, thread/read and archive passed")
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    run()
