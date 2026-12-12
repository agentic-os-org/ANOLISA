"""Opt-in native subagent identity probe. Only the local model sends tool calls."""

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from fixtures.subagent_model import Model, parent_calls

EVENTS = ("PreToolUse", "PostToolUse", "SubagentStart", "SubagentStop")


def project(callback: dict) -> dict:
    """Keep native identity fields and known synthetic result tokens only."""
    response = callback.get("tool_response")
    if not isinstance(response, dict):
        response = {}
    result = callback.get("last_assistant_message", callback.get("response"))
    return {
        "event": callback["hook_event_name"],
        "session": callback["session_id"],
        "tool": callback.get("tool_name"),
        "call": callback.get("tool_use_id", callback.get("tool_call_id")),
        "launched": response.get("agentId"),
        "child": callback.get("agent_id"),
        "role": callback.get("agent_type", callback.get("agent_name")),
        "result": result if result in ("result-A", "result-B") else None,
    }


def valid_ids(values: set) -> bool:
    return all(isinstance(value, str) and value.strip() for value in values)


def check(host: str, callbacks: list[dict]) -> dict:
    """Verify a complete two-call fixture, without using name or order as identity."""
    expected = parent_calls(host)
    sessions = {item["session"] for item in callbacks}
    if len(sessions) != 1 or not valid_ids(sessions):
        raise ValueError("expected one native parent session")
    groups = {
        name: [item for item in callbacks if item["event"] == name] for name in EVENTS
    }
    if len(callbacks) != 8 or any(len(group) != 2 for group in groups.values()):
        raise ValueError("incomplete or duplicate Hook callbacks")
    for name in ("PreToolUse", "PostToolUse"):
        if any(item["tool"] != "Agent" for item in groups[name]):
            raise ValueError("unexpected parent tool")
        if {item["call"] for item in groups[name]} != set(expected):
            raise ValueError("parent call IDs differ from the model requests")

    starts, stops = groups["SubagentStart"], groups["SubagentStop"]
    roles = {item["role"] for item in starts + stops}
    if len(roles) != 1 or not valid_ids(roles):
        raise ValueError("expected two children of the same type")
    if {item["result"] for item in stops} != set(expected.values()):
        raise ValueError("expected both synthetic child results")

    launched = {item["launched"]: item["call"] for item in groups["PostToolUse"]}
    if host == "claude":
        if len(launched) != 2 or not valid_ids(set(launched)):
            raise ValueError("expected two distinct native child IDs")
        for group in (starts, stops):
            if {item["child"] for item in group} != set(launched):
                raise ValueError("missing or mismatched child IDs")
        for item in stops:
            call = launched[item["child"]]
            if item["result"] != expected[call]:
                raise ValueError("result attached to the wrong parent call")
        identity = "linked"
    else:
        if set(launched) != {None} or any(
            item["child"] is not None for item in starts + stops
        ):
            raise ValueError("review the new native child identity fields")
        identity = "unknown"
    # A message or an asynchronous launch acknowledgement cannot establish success.
    return {
        "host": host,
        "parent_calls": 2,
        "child_identity": identity,
        "child_results": 2,
        "terminal_status": "unknown",
    }


def configure(host: str, root: Path, url: str) -> tuple[list[str], dict]:
    home = root / "home"
    home.mkdir()
    (root / "work").mkdir()
    (root / "tmp").mkdir()
    env = {
        "TMPDIR": str(root / "tmp"),
        "CLAUDE_CODE_TMPDIR": str(root / "tmp"),
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "NO_COLOR": "1",
        "NO_PROXY": "127.0.0.1,localhost",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "HTTP_PROXY": "http://127.0.0.1:1",
    }
    hook = shlex.join(
        [
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            "--capture",
            str(root / "events"),
        ]
    )
    if host == "claude":
        env.update(
            ANTHROPIC_BASE_URL=url,
            ANTHROPIC_API_KEY="offline",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
        )
        settings = home / "settings.json"
        settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        event: [{"hooks": [{"type": "command", "command": hook}]}]
                        for event in EVENTS
                    }
                }
            )
        )
        args = [
            "--tools",
            "Agent",
            "--setting-sources",
            "",
            "--settings",
            str(settings),
            "--strict-mcp-config",
            "--no-session-persistence",
            "--model",
            "claude-sonnet-4-6",
        ]
    else:
        config = home / ".kimi-code"
        config.mkdir()
        (config / "config.toml").write_text(
            f'''default_model = "demo"
[providers.local]
type = "openai"
base_url = "{url}/v1"
api_key = "offline"
[models.demo]
provider = "local"
model = "demo"
max_context_size = 100000
'''
            + "".join(
                f'[[hooks]]\nevent = "{event}"\ncommand = {json.dumps(hook)}\n'
                for event in EVENTS
            )
        )
        args = []
    return ["-p", "Start two agents", *args], env


def probe(host: str, executable: str) -> dict:
    with (
        tempfile.TemporaryDirectory(prefix="aw-subagent-") as temp,
        Model(host) as model,
    ):
        root = Path(temp)
        args, env = configure(host, root, f"http://127.0.0.1:{model.server_port}")
        thread = threading.Thread(target=model.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            with subprocess.Popen(
                [executable, *args],
                cwd=root / "work",
                env=env,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as process:
                try:
                    status = process.wait(timeout=40)
                except subprocess.TimeoutExpired:
                    raise RuntimeError("CLI probe timed out") from None
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=5)
                if status:
                    raise RuntimeError(f"CLI exited with status {status}")
        finally:
            model.shutdown()
            thread.join(timeout=5)
        if len(model.children) != 2 or model.barrier.broken:
            raise ValueError("two concurrent child requests were not observed")
        events = root / "events"
        if not events.exists():
            raise ValueError("CLI did not deliver any native callbacks")
        records = [json.loads(line) for line in events.read_text().splitlines()]
        return check(host, records)


def main():
    signal.signal(signal.SIGTERM, lambda signum, _: sys.exit(128 + signum))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=("claude", "kimi"))
    args = parser.parse_args()
    executable = shutil.which(args.host)
    if not executable:
        parser.error(f"install {args.host} on PATH before running the probe")
    print(json.dumps(probe(args.host, str(Path(executable).absolute()))))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--capture":
        with Path(sys.argv[2]).open("a") as output:
            output.write(json.dumps(project(json.load(sys.stdin))) + "\n")
    else:
        main()
