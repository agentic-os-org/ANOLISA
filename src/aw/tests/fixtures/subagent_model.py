"""Loopback model for the two concurrent, same-type Agent calls in subagent_probe."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKENS = ("A", "B")


def parent_calls(host: str) -> dict[str, str]:
    """Return the fixture's native call IDs and expected child results."""
    prefix = "toolu_" if host == "claude" else "call_"
    return {prefix + token: "result-" + token for token in TOKENS}


def agent_input(token: str) -> dict:
    return {
        "description": "Run the same check",
        "prompt": "Return fixture token " + token,
    }


def messages_stream(calls: dict, text: str) -> str:
    blocks = [
        {
            "type": "tool_use",
            "name": "Agent",
            "id": call,
            "input": {**agent_input(token), "subagent_type": "general-purpose"},
        }
        for call, token in zip(calls, TOKENS)
    ] or [{"type": "text", "text": text}]
    message = {
        "id": "msg_" + text,
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    events = [{"type": "message_start", "message": message}]
    for index, block in enumerate(blocks):
        if block["type"] == "text":
            initial = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": text}
        else:
            initial = {**block, "input": {}}
            delta = {
                "type": "input_json_delta",
                "partial_json": json.dumps(block["input"]),
            }
        events.extend(
            [
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": initial,
                },
                {"type": "content_block_delta", "index": index, "delta": delta},
                {"type": "content_block_stop", "index": index},
            ]
        )
    events.extend(
        [
            {
                "type": "message_delta",
                "usage": {"output_tokens": 1},
                "delta": {
                    "stop_reason": "tool_use" if calls else "end_turn",
                    "stop_sequence": None,
                },
            },
            {"type": "message_stop"},
        ]
    )
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )


def chat_stream(calls: dict, text: str) -> str:
    delta = {"role": "assistant", "content": text}
    if calls:
        delta["content"] = ""
        delta["tool_calls"] = [
            {
                "id": call,
                "type": "function",
                "index": index,
                "function": {
                    "name": "Agent",
                    "arguments": json.dumps(agent_input(token)),
                },
            }
            for index, (call, token) in enumerate(zip(calls, TOKENS))
        ]
    data = ""
    for part, reason in ((delta, None), ({}, "tool_calls" if calls else "stop")):
        chunk = {
            "id": "chatcmpl-" + text,
            "object": "chat.completion.chunk",
            "model": "demo",
            "choices": [{"index": 0, "delta": part, "finish_reason": reason}],
        }
        data += "data: " + json.dumps(chunk) + "\n\n"
    return data + "data: [DONE]\n\n"


class Model(ThreadingHTTPServer):
    """A barrier proves simultaneous child requests independently of Hook order."""

    def __init__(self, host: str):
        super().__init__(("127.0.0.1", 0), Handler)
        self.host = host
        self.children = set()
        self.lock = threading.Lock()
        self.barrier = threading.Barrier(2, timeout=8)
        self.started = False

    def respond(self, messages: list) -> str:
        prompts = [item["content"] for item in messages if item["role"] == "user"]
        inputs = json.dumps(prompts)
        calls = {}
        text = "done"
        with self.lock:
            if not self.started and "Start two agents" in inputs:
                self.started = True
                calls = parent_calls(self.host)
                text = "launch"
            elif not any(item["role"] == "assistant" for item in messages):
                # Only the fixture's model uses prompts to choose a synthetic reply.
                for token in TOKENS:
                    if (
                        agent_input(token)["prompt"] in inputs
                        and token not in self.children
                    ):
                        self.children.add(token)
                        text = "result-" + token
                        break
        if text.startswith("result-"):
            try:
                self.barrier.wait()
            except threading.BrokenBarrierError:
                text = "no overlap"
        stream = messages_stream if self.host == "claude" else chat_stream
        return stream(calls, text)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        path = self.path.split("?", 1)[0]
        if path == "/v1/messages/count_tokens":
            data = b'{"input_tokens":1}'
            media = "application/json"
        elif path in ("/v1/messages", "/v1/chat/completions") and body.get("stream"):
            data = self.server.respond(body["messages"]).encode()
            media = "text/event-stream"
        else:
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
