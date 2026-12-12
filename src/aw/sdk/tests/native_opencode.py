"""Exercise the OpenCode V2 example with a local model and real file effects."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread

from direct_contract import exchange
from opencode_contract import EVENTS, PLUGIN
from source_contract import source_service


class Model(BaseHTTPRequestHandler):
    """A fixed tool sequence, independent of prompt content or external credentials."""

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        history = [item for item in body["messages"] if item["role"] == "tool"]
        delta = {"role": "assistant", "content": "done"}
        finish = "stop"
        if body.get("tools"):
            self.server.history = history
            status = exchange(self.server.control, None, {"method": "status"})
            self.server.bindings.append(status["result"]["bindings"])
            index = len(history)
            if index < len(self.server.calls):
                name, args = self.server.calls[index]
                delta = {"role": "assistant", "tool_calls": [{
                    # The model can reuse a call ID across different messages.
                    "id": "fixture-repeated", "index": 0, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }]}
                finish = "tool_calls"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for data, reason in [(delta, None), ({}, finish)]:
            packet = {
                "id": "chatcmpl-test", "object": "chat.completion.chunk",
                "created": 1, "model": "sample",
                "choices": [{"index": 0, "delta": data, "finish_reason": reason}],
            }
            self.wfile.write(f"data: {json.dumps(packet)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


def check(aw: Path, cli: Path, sdk: Path, root: Path) -> None:
    project = root / "project"
    config = project / ".opencode"
    plugins = config / "plugins"
    plugins.mkdir(parents=True)
    home = root / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "SHELL": "/bin/bash"}
    version = subprocess.check_output([cli, "--version"], env=env, text=True, timeout=10).strip()
    assert version == "opencode v2.5.1", version
    subprocess.run(
        ["npm", "install", "--offline", "--no-audit", "--no-fund", "--ignore-scripts",
         "--prefix", str(config), sdk],
        cwd=project, env=env, check=True, timeout=30,
    )
    shutil.copyfile(PLUGIN, plugins / "aw.js")
    note = project / "note.txt"
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        model.calls = [
            ("write", {"path": str(note), "content": "hello"}),
            ("read", {"path": str(note)}),
            ("write", {"path": str(project / "blocked.txt"), "content": "deny"}),
            ("shell", {"command": "printf shell-marker", "description": "Print a marker"}),
        ]
        model.history = []
        (project / "opencode.json").write_text(json.dumps({"providers": {"local": {
            "name": "Fixture", "env": ["FIXTURE_KEY"],
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{model.server_port}/v1"},
            "models": {"sample": {"name": "Sample"}},
        }}}))
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            with source_service(str(aw), root, EVENTS, record_ids=True) as (control, endpoint, log):
                model.control = control
                model.bindings = []
                result = subprocess.run(
                    [cli, "run", "--standalone", "--auto", "--format", "json", "--title", "Test",
                     "--model", "local/sample", "Use the sample tools"],
                    cwd=project, env=dict(env, AW_SOCKET=str(endpoint), FIXTURE_KEY="local"),
                    text=True, capture_output=True, timeout=45,
                )
                assert result.returncode == 0, result.stdout + result.stderr
                assert exchange(control, None, {"method": "status"})["result"]["bindings"] == 0
                rows = [json.loads(line) for line in log.read_text().splitlines()]
        finally:
            model.shutdown()
            thread.join(timeout=5)

        assert note.read_text().strip() == "hello"
        assert not (project / "blocked.txt").exists()
        # No task before the first tool. The instance and run stay bound even
        # across a denied call, then both disappear when the CLI exits.
        assert model.bindings == [0, 2, 2, 2, 2], model.bindings
        assert len(model.history) == len(model.calls), model.history
        assert all(item["tool_call_id"] == "fixture-repeated" for item in model.history)
        assert "hello" in model.history[1]["content"]
        assert "source_denied" in model.history[2]["content"]
        assert "shell-marker" in model.history[3]["content"]
        assert len({row["session_id"] for row in rows}) == 1
        assert [(row["tool"], row["event"], row["call_id"]) for row in rows] == [
            (name, event, "fixture-repeated")
            for index, (name, _) in enumerate(model.calls)
            for event in (EVENTS[:1] if index == 2 else EVENTS)
        ], rows
        print(json.dumps({"version": version, "events": len(rows), "status": "passed"}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for flag in ("--aw", "--opencode", "--sdk"):
        parser.add_argument(flag, required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="aw-opencode-") as directory:
        check(args.aw.resolve(), args.opencode.resolve(), args.sdk.resolve(), Path(directory))
