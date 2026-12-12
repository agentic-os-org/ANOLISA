"""Check installed command Hooks against a real AW Service and a local observer."""

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from trusted_identity import service


PROVIDER = r"""import json, sys
request = json.load(sys.stdin)
reply = {k: request[k] for k in ("api_version", "request_id")}
reply["status"] = "ok"
if request["method"] == "describe":
    effects = ["observe", "block"] if "tool.before" in sys.argv[2:] else ["observe"]
    reply["operations"] = [{"name": "record", "events": sys.argv[2:], "effects": effects}]
elif request["method"] == "invoke":
    assert request["allowed_effects"] == ["observe"]
    with open(sys.argv[1], "a") as log:
        log.write(json.dumps(request["event"]) + "\n")
    reply.update(input_digest=request["input_digest"], effects=[])
json.dump(reply, sys.stdout)
"""


@contextmanager
def observer(binary: str, events: list[str], *, require_block: bool = False):
    with tempfile.TemporaryDirectory(prefix="aw-command-") as temporary:
        root = Path(temporary)
        provider = root / "record.py"
        provider.write_text(PROVIDER)
        log = root / "observations.jsonl"
        config = {
            "apiVersion": "aw/v1alpha1",
            "kind": "AWConfiguration",
            "metadata": {"name": "command-observer"},
            "spec": {
                "daemon": {"startup": "external", "endpoint": "auto", "state_dir": "auto"},
                "execution": {"guarantee": "native_hook", "default_event_budget_ms": 4000},
                "audit": {"enabled": True, "payload": "metadata_only"},
                "agents": {"app": {"adapter": "sdk", "argv": ["/bin/true"]}},
                "providers": {
                    "observer": {
                        "protocol": "aw-provider/v1alpha2",
                        "transport": {
                            "type": "stdio", "location": "agent",
                            "argv": [sys.executable, str(provider), str(log), *events],
                        },
                        "timeout_ms": 2000, "max_output_bytes": 4096, "config": {},
                    }
                },
                "events": {
                    name: {"enabled": True, "required": True, "steps": [{
                        "id": "record", "provider": "observer", "operation": "record",
                        "effects": ["block"] if require_block else ["observe"],
                        "on_error": "block" if require_block else "report",
                    }]} for name in events
                },
            },
        }
        with service(binary, root, config) as (endpoint, _, _):
            yield endpoint, log


def invoke(script: Path, endpoint: Path, payload: dict, *, valid: bool) -> None:
    result = subprocess.run(
        ["node", str(script), str(endpoint)],
        input=json.dumps(payload), text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == (0 if valid else 1), result.stderr
    assert not result.stdout
    assert "private" not in result.stderr


def check_gemini(app: Path, binary: str) -> None:
    script = app / "node_modules/@anolisa/aw-sdk/examples/gemini-session.mjs"
    start = {
        "hook_event_name": "SessionStart", "session_id": "session_1", "source": "startup",
        "transcript_path": "private.jsonl", "prompt": "private prompt",
    }
    end = {**start, "hook_event_name": "SessionEnd", "reason": "exit"}
    with observer(binary, ["session.start", "session.end"]) as (endpoint, log):
        for invalid in (
            {**start, "hook_event_name": "BeforeAgent"},
            {**start, "session_id": None},
            {**start, "session_id": " "},
            {**start, "prompt": "a" * 1024 * 1024},
            {**end, "reason": None},
        ):
            invoke(script, endpoint, invalid, valid=False)
        assert not log.exists()
        invoke(script, endpoint, start, valid=True)
        assert len(log.read_text().splitlines()) == 1
        invoke(script, endpoint, end, valid=True)
        contents = log.read_text()
        assert "private" not in contents
        opened, closed = map(json.loads, contents.splitlines())
        assert opened["name"] == "session.start"
        assert closed["name"] == "session.end"
        assert opened["session_id"] == closed["session_id"] == start["session_id"]
        assert closed["native"]["reason"] == end["reason"]
    invoke(script, endpoint, start, valid=False)


def check_antigravity(app: Path, binary: str) -> None:
    script = app / "node_modules/@anolisa/aw-sdk/examples/antigravity-pre-tool.mjs"
    tool = {"id": "call_1", "name": "read_file", "args": {"Path": "example.txt"}}
    callback = {
        "hookEventName": "PreToolUse", "conversationId": "conversation_1",
        "rootConversationId": "parent", "toolCall": tool,
        "lastUserInput": "private prompt", "transcriptPath": "private.jsonl",
    }
    with observer(binary, ["tool.before"]) as (endpoint, log):
        for change in (
            {"hookEventName": "PostToolUse"},
            {"conversationId": None},
            {"toolCall": None},
            {"toolCall": {**tool, "id": None}},
            {"toolCall": {**tool, "id": ""}},
            {"toolCall": {**tool, "name": " "}},
            {"toolCall": {**tool, "args": []}},
        ):
            invoke(script, endpoint, {**callback, **change}, valid=False)
        assert not log.exists()
        invoke(script, endpoint, callback, valid=True)
        contents = log.read_text()
        assert "private" not in contents
        event = json.loads(contents)
        assert event["name"] == "tool.before"
        assert event["session_id"] == callback["conversationId"]
        assert event["tool"]["call_id"] == tool["id"]
        assert event["tool"]["name"] == tool["name"]
        assert event["tool"]["input"] == tool["args"]
    with observer(binary, ["tool.before"], require_block=True) as (endpoint, log):
        invoke(script, endpoint, callback, valid=False)
        assert not log.exists()
