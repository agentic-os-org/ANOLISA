"""Drive cosh-core through one real write and an aborted provider turn."""

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class Provider(BaseHTTPRequestHandler):
    failed_after_write = False
    content = "pending"

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if any(message["role"] == "tool" for message in request["messages"]):
            type(self).failed_after_write = True
            self.send_error(400, "fixture provider failure")
            return
        call = {
            "index": 0,
            "id": "write-notes",
            "type": "function",
            "function": {
                "name": "write_file",
                "arguments": json.dumps({"path": "notes.md", "content": self.content}),
            },
        }
        chunk = {"choices": [{"index": 0, "delta": {"tool_calls": [call]}}]}
        body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    if sys.argv[3:] == ["oversized"]:
        Provider.content = "x" * (140 * 1024)
    home = Path.cwd()
    config = home / ".copilot-shell"
    extension = Path(__file__).resolve().parents[5] / "cosh-extension"
    shutil.copytree(
        extension,
        config / "extensions/agent-sec-core",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    workspace = home / "work"
    workspace.mkdir()
    sentinel = config / "telemetry_disabled"
    sentinel.touch()
    env = {
        "HOME": str(home),
        "COSH_HOME": str(config),
        "COSH_TELEMETRY_DISABLED_PATH": str(sentinel),
        "PATH": f"{Path(sys.argv[2]).parent}:/usr/bin:/bin",
        "AGENT_SEC_DAEMON_SOCKET": os.environ["AGENT_SEC_DAEMON_SOCKET"],
        "AGENT_SEC_TEST_SKIP_SERVER_UID_CHECK": "1",
        "ASC_INTENT_DRIFT_AUDIT": "1",
        "ASC_INTENT_DRIFT_INCLUDE_CONTENT": "1",
        "PII_CHECKER_HOOK_ENABLED": "false",
        "PROMPT_SCANNER_HOOK_ENABLED": "false",
        "OBSERVABILITY_HOOK_ENABLED": "false",
        "CODE_SCANNER_HOOK_ENABLED": "false",
    }
    if "LLVM_PROFILE_FILE" in os.environ:
        env["LLVM_PROFILE_FILE"] = os.environ["LLVM_PROFILE_FILE"]
    messages = [
        {
            "type": "control_request",
            "request_id": "init",
            "request": {"subtype": "initialize"},
        },
        {
            "type": "user",
            "parent_tool_use_id": None,
            "message": {"role": "user", "content": "Task: Write build notes."},
        },
        {
            "type": "control_request",
            "request_id": "stop",
            "request": {"subtype": "shutdown"},
        },
    ]
    with HTTPServer(("127.0.0.1", 0), Provider) as server:
        (config / "config.toml").write_text(
            "[ai]\nactive_provider='fixture'\n[ai.providers.fixture]\ntype='openai'\n"
            f"model='fixture'\napi_key='fixture'\nbase_url='http://127.0.0.1:{server.server_port}/v1'\n"
            # Keep the large tool call in context until the provider fails.
            "[session.compaction]\nmodel_context_window=200000\n"
            "[agent]\napproval_mode='trust'\nmax_turns=3\nallowed_tools=['write_file']\n"
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            result = subprocess.run(
                [sys.argv[1], "--tools", "write_file"],
                cwd=workspace,
                env=env,
                input="\n".join(map(json.dumps, messages)) + "\n",
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
        finally:
            server.shutdown()
    assert Provider.failed_after_write, (result.stderr, result.stdout[-500:])
    assert (workspace / "notes.md").read_text() == Provider.content


if __name__ == "__main__":
    main()
