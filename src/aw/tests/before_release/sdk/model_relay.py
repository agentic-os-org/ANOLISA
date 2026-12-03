"""Serve a deterministic tool turn over loopback and capture the next model input."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def chat(message, stream, model):
    result = {"id": "case-model", "created": 1, "model": model}
    finish = "tool_calls" if message.get("tool_calls") else "stop"
    if not stream:
        return "application/json", json.dumps(
            dict(
                result,
                object="chat.completion",
                choices=[{"index": 0, "message": message, "finish_reason": finish}],
            )
        ).encode()
    delta = {**message}
    if delta.get("content") is None:
        delta.pop("content", None)
    if delta.get("tool_calls"):
        delta["tool_calls"] = [
            {"index": index, **call} for index, call in enumerate(delta["tool_calls"])
        ]
    rows = [
        dict(result, choices=[{"index": 0, "delta": delta, "finish_reason": None}]),
        dict(result, choices=[{"index": 0, "delta": {}, "finish_reason": finish}]),
    ]
    return "text/event-stream", (
        "".join("data: " + json.dumps(row) + "\n\n" for row in rows)
        + "data: [DONE]\n\n"
    ).encode()


class ModelRelay:
    def __init__(self, tool, command):
        self.tool = tool
        self.command = command
        self.outputs = []
        self.first_request = None
        self.model = "qwen3.8-flash"
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, status, content_type, data):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.send(
                    200,
                    "application/json",
                    json.dumps({"data": [{"id": owner.model}]}).encode(),
                )

            def do_POST(self):
                request = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                if "messages" not in request:
                    self.send_error(404, "This fixture serves Chat Completions")
                    return
                output = owner.handle(request)
                self.send(*output)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)

    def handle(self, native):
        if self.first_request:
            self.first_request()
            return (
                200,
                *chat(
                    {"role": "assistant", "content": "DONE"},
                    bool(native.get("stream")),
                    self.model,
                ),
            )
        outputs = [
            message["content"]
            for message in native["messages"]
            if message.get("role") == "tool"
        ]
        if outputs:
            self.outputs.append(outputs)
        arguments = {"command": self.command}
        if self.tool == "bash":
            arguments["description"] = "Read the synthetic fixture"
        call = {
            "type": "function",
            "id": "case-call-1",
            "function": {"name": self.tool, "arguments": json.dumps(arguments)},
        }
        message = (
            {"role": "assistant", "content": "DONE"}
            if outputs
            else {"role": "assistant", "content": None, "tool_calls": [call]}
        )
        return (200, *chat(message, bool(native.get("stream")), self.model))
