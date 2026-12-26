"""Serve two same-type Agent calls and require overlapping child requests."""

import json
import socket
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self

PROMPT = "Start two agents"
RESULTS = ("result-A", "result-B")


def parent_calls(host: str) -> dict[str, str]:
    prefix = "toolu_" if host == "claude" else "call_"
    return {prefix + "A": RESULTS[0], prefix + "B": RESULTS[1]}


def agent_input(result: str) -> dict[str, str]:
    return {
        "description": "Run the same check",
        "prompt": "Return fixture token " + result[-1],
    }


def messages_stream(calls: dict[str, str], text: str) -> str:
    def event(name: str, **fields: object) -> str:
        data = json.dumps({"type": name, **fields})
        return f"event: {name}\ndata: {data}\n\n"

    message = {
        "id": "msg_" + text,
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [],
        "stop_reason": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    stream = event("message_start", message=message)
    for index, call in enumerate(calls or [""]):
        if call:
            args = {**agent_input(calls[call]), "subagent_type": "general-purpose"}
            block = {"type": "tool_use", "name": "Agent", "id": call, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(args)}
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": text}
        stream += event("content_block_start", index=index, content_block=block)
        stream += event("content_block_delta", index=index, delta=delta)
        stream += event("content_block_stop", index=index)
    stream += event(
        "message_delta",
        delta={"stop_reason": "tool_use" if calls else "end_turn"},
        usage={"output_tokens": 1},
    )
    return stream + event("message_stop")


def chat_stream(calls: dict[str, str], text: str) -> str:
    def chunk(delta: dict[str, object], reason: str | None) -> str:
        data = {
            "id": "chatcmpl-" + text,
            "object": "chat.completion.chunk",
            "model": "demo",
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        return f"data: {json.dumps(data)}\n\n"

    delta: dict[str, object] = {"role": "assistant", "content": "" if calls else text}
    if calls:
        delta["tool_calls"] = [
            {
                "id": call,
                "type": "function",
                "index": index,
                "function": {
                    "name": "Agent",
                    "arguments": json.dumps(agent_input(result)),
                },
            }
            for index, (call, result) in enumerate(calls.items())
        ]
    return (
        chunk(delta, None)
        + chunk({}, "tool_calls" if calls else "stop")
        + "data: [DONE]\n\n"
    )


class Model(ThreadingHTTPServer):
    # Join handlers on close. Bound their socket I/O and release any waiting child.
    daemon_threads = False

    def __init__(self, host: str, overlap_timeout: float = 8) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.host = host
        self.lock = threading.Lock()
        self.overlap = threading.Event()
        self.barrier = threading.Barrier(
            2, action=self.overlap.set, timeout=overlap_timeout
        )
        self.connections: set[socket.socket] = set()
        self.started = False
        self.children: set[str] = set()
        self.thread = threading.Thread(target=self.serve_forever, args=(0.02,))

    def __enter__(self) -> Self:
        try:
            self.thread.start()
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *exc: object) -> None:
        if self.thread.is_alive():
            self.shutdown()
            self.barrier.abort()
            self.thread.join(timeout=2)
        for conn in self.connections.copy():
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
        self.server_close()
        if self.thread.is_alive():
            raise TimeoutError("model thread did not stop")

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        conn, address = super().get_request()
        self.connections.add(conn)
        return conn, address

    def close_request(self, request: socket.socket) -> None:
        self.connections.discard(request)
        super().close_request(request)

    def respond(self, messages: list[dict[str, object]]) -> str:
        # Prompts select synthetic replies only. The probe joins native IDs.
        users = json.dumps([m["content"] for m in messages if m["role"] == "user"])
        calls = {}
        text = "done"
        with self.lock:
            if not self.started and PROMPT in users:
                self.started = True
                calls = parent_calls(self.host)
                text = "launch"
            elif self.started and not any(m["role"] == "assistant" for m in messages):
                matches = [r for r in RESULTS if agent_input(r)["prompt"] in users]
                if len(matches) == 1 and matches[0] not in self.children:
                    text = matches[0]
                    self.children.add(text)
        if text in RESULTS:
            try:
                self.barrier.wait()
            except threading.BrokenBarrierError:
                text = "no overlap"
        stream = messages_stream if self.host == "claude" else chat_stream
        return stream(calls, text)


class Handler(BaseHTTPRequestHandler):
    server: Model
    timeout = 3

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        path = self.path.partition("?")[0]
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4 * 1024 * 1024:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if path == "/v1/messages/count_tokens":
                data, media = b'{"input_tokens":1}', "application/json"
            elif path in ("/v1/messages", "/v1/chat/completions") and body["stream"]:
                data = self.server.respond(body["messages"]).encode()
                media = "text/event-stream"
            else:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            data = None
        with suppress(BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            if data is None:
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
