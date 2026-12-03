"""Deterministic Responses stream; only the pinned Codex runtime executes tools."""

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread


class Model:
    def __init__(self, directory, mode):
        self.directory = directory
        self.mode = mode
        self.requests = []
        self.calls = 0
        self.outputs = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append(request)
                (directory / "requests.json").write_text(json.dumps(owner.requests, indent=2))
                items = owner.reply(request)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for item in items:
                    self.wfile.write(("data: " + json.dumps(item) + "\n\n").encode())
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        assert not self.thread.is_alive()

    def reply(self, request):
        self.outputs = [item["output"] for item in request.get("input", [])
                        if isinstance(item, dict) and item.get("type") in ("function_call_output", "custom_tool_call_output")]
        command = None
        if self.calls == 0:
            command = "printf AW_NATIVE_OUTPUT; printf AW_NATIVE_ERROR >&2; exit 7"
            if self.mode == "before-release":
                command = "/bin/cat fixture.txt"
            if self.mode in ("deny", "retry", "offline", "native-deny", "native-rewrite", "native-rewrite-required"):
                command = "printf ORIGINAL > AW_MUST_NOT_EXIST"
            if self.mode == "lost-service":
                command = "echo once >> AW_EXECUTED; printf sample-%s pii"
            if self.mode == "native-rewrite-deny":
                command = "printf CANDIDATE > AW_MUST_NOT_EXIST"
            if self.mode in ("shell_allowed", "compression_adopted", "compression_recoverable_failure", "responses_cmd_rejected"):
                command = "printf x >> shell-executed && cat sample.json"
            if self.mode in ("shell_denied", "shell_required_failure"):
                command = "printf denied > denied.marker && cat sample.json"
            if self.mode == "shell_changed_after_check":
                command = "printf original > original.marker && cat sample.json"
            if self.mode in ("long", "replace-long"):
                command = "sleep 1.2; printf AW_LONG_DONE"
            if self.mode == "worker-shell-environment":
                command = 'test -z "${AW_CODEX_WORKER_NONCE+x}${AW_CODEX_CONFIG+x}" && printf ISOLATED'
            if self.mode in ("gateway-provider-failure", "recover-after-failure"):
                command = "printf AW_SCAN_%s UNAVAILABLE"
            if self.mode == "replace-gateway":
                command = "printf 'left sample-%s sample-%s right\\n' credential pii"
            if self.mode == "replace-parallel":
                command = "printf AW_SECRET_A"
        elif self.mode == "recover-after-failure" and self.calls == 1:
            command = "printf sample-pii"
        elif self.mode == "retry" and self.calls == 1:
            command = "printf CANDIDATE > AW_MUST_NOT_EXIST"
        if self.mode == "replace-apply" and self.calls == 0:
            self.calls += 1
            item = {"type": "custom_tool_call", "id": "fc_1", "call_id": "call_1",
                    "name": "apply_patch", "input":
                        "*** Begin Patch\n*** Add File: AW_PATCHED\n+created\n*** End Patch"}
        elif self.mode == "lost-service" and self.calls in (1, 2):
            # Exercise the frame size and exact-number boundaries independently.
            arguments = ({"value": "large", "padding": "x" * 1048576} if self.calls == 1
                         else {"value": "ok", "id": 9007199254740993})
            self.calls += 1
            item = {"type": "function_call", "id": f"fc_{self.calls}", "call_id": f"call_{self.calls}",
                    "namespace": "mcp__fixture", "name": "echo", "arguments": json.dumps(arguments)}
        elif self.mode in ("replace-mcp", "replace-mcp-default", "replace-mcp-large", "replace-media") and self.calls == 0:
            self.calls += 1
            item = {"type": "function_call", "id": "fc_1", "call_id": "call_1",
                    "namespace": "mcp__fixture", "name": "echo",
                    "arguments": json.dumps({"value": "large" if self.mode == "replace-mcp-large" else "ok"})}
        elif command is not None:
            self.calls += 1
            item = {"type": "function_call", "id": f"fc_{self.calls}", "call_id": f"call_{self.calls}",
                    "name": "exec_command", "arguments": json.dumps({"cmd": command, "yield_time_ms": 1000, "max_output_tokens": 10000 if self.mode in ("shell_allowed", "shell_denied", "shell_required_failure", "shell_changed_after_check", "compression_adopted", "compression_recoverable_failure", "responses_cmd_rejected") else 1000})}
        elif self.mode in ("long", "replace-long") and self.outputs and "Process running with session ID" in str(self.outputs[-1]):
            match = re.search(r"Process running with session ID (\d+)", str(self.outputs[-1]))
            assert match
            self.calls += 1
            assert self.calls < 5, "long-command polling exceeded fixture deadline"
            item = {"type": "function_call", "id": f"fc_{self.calls}", "call_id": f"call_{self.calls}",
                    "name": "write_stdin", "arguments": json.dumps({"session_id": int(match[1]), "chars": "", "yield_time_ms": 1000})}
        else:
            item = {"type": "message", "id": "message_final", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "AW_CODEX_DONE", "annotations": []}]}
        items = [item]
        if self.mode == "replace-parallel" and self.calls == 1:
            self.calls += 1
            items.append({"type": "function_call", "id": "fc_2", "call_id": "call_2",
                          "name": "exec_command", "arguments": json.dumps({"cmd": "printf AW_SECRET_B",
                              "yield_time_ms": 1000, "max_output_tokens": 1000})})
        response = {"id": f"response_{len(self.requests)}", "object": "response", "status": "completed",
                    "output": items, "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20}}
        events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": []}}]
        if item["type"] == "message":
            events.append({"type": "response.output_text.delta", "output_index": 0, "content_index": 0,
                           "item_id": item["id"], "delta": "AW_CODEX_DONE"})
        for index, output in enumerate(items):
            events.append({"type": "response.output_item.added", "output_index": index, "item": output})
            events.append({"type": "response.output_item.done", "output_index": index, "item": output})
        events.append({"type": "response.completed", "response": response})
        return events
