"""Check native subagent identity with two concurrent, same-type Agent calls."""

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from subagent_model import PROMPT, RESULTS, Model, parent_calls

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from native_cleanup import own_children, reap_children, wait_child

EVENTS = ("PreToolUse", "PostToolUse", "SubagentStart", "SubagentStop")
Record = dict[str, str]


class ProbeError(ValueError):
    """A diagnostic safe to print without native payloads."""


def project(host: str, callback: dict[str, object]) -> Record:
    """Keep structured identity fields and known fixture results only."""
    claude = host == "claude"
    response = callback.get("tool_response")
    result = callback.get("last_assistant_message" if claude else "response")
    fields = {
        "event": callback.get("hook_event_name"),
        "session": callback.get("session_id"),
        "tool": callback.get("tool_name"),
        "call": callback.get("tool_use_id" if claude else "tool_call_id"),
        "launched": response.get("agentId") if isinstance(response, dict) else None,
        "child": callback.get("agent_id"),
        "role": callback.get("agent_type" if claude else "agent_name"),
        "result": result if result in RESULTS else None,
    }
    return {k: v if isinstance(v, str) else "" for k, v in fields.items()}


def check(host: str, records: list[Record]) -> dict[str, str | int]:
    """Verify a one-to-one join in one native session, then check result routing."""
    groups = [[r for r in records if r["event"] == name] for name in EVENTS]
    if len(records) != 8 or any(len(group) != 2 for group in groups):
        raise ProbeError("incomplete or duplicate callbacks")
    before, after, starts, stops = groups
    for key, rows in (("session", records), ("role", starts + stops)):
        value = rows[0][key]
        if not value.strip() or any(row[key] != value for row in rows):
            raise ProbeError(f"expected a single native {key}")

    expected = parent_calls(host)
    for group in (before, after):
        if any(r["tool"] != "Agent" for r in group):
            raise ProbeError("unexpected parent tool")
        if {r["call"] for r in group} != set(expected):
            raise ProbeError("missing or duplicate parent call ID")
    if {r["result"] for r in stops} != set(RESULTS):
        raise ProbeError("missing or duplicate child result")

    launches = {r["launched"]: r["call"] for r in after}
    if host == "kimi":
        if any(launches) or any(r["child"] for r in starts + stops):
            raise ProbeError("review unexpected native child IDs")
        identity = "unknown"
    else:
        if len(launches) != 2 or not all(child.strip() for child in launches):
            raise ProbeError("missing or duplicate launch ID")
        for group in (starts, stops):
            if {r["child"] for r in group} != set(launches):
                raise ProbeError("missing or mismatched child IDs")
        for stop in stops:
            if stop["result"] != expected[launches[stop["child"]]]:
                raise ProbeError("result attached to the wrong parent call")
        identity = "linked"

    # Neither a launch acknowledgement nor a message proves a terminal state.
    return {
        "host": host,
        "parent_calls": len(before),
        "child_identity": identity,
        "child_results": len(stops),
        "terminal_status": "unknown",
    }


def configure(host: str, root: Path, url: str) -> tuple[list[str], dict[str, str]]:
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
    script = str(Path(__file__).resolve())
    hook = shlex.join(
        [sys.executable, "-B", script, "--capture", host, str(root / "events")]
    )
    if host == "claude":
        env.update(
            ANTHROPIC_BASE_URL=url,
            ANTHROPIC_API_KEY="offline",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
        )
        settings = home / "settings.json"
        hooks = {
            event: [{"hooks": [{"type": "command", "command": hook}]}]
            for event in EVENTS
        }
        settings.write_text(json.dumps({"hooks": hooks}))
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
            f"""default_model = "demo"
[providers.local]
type = "openai"
base_url = "{url}/v1"
api_key = "offline"
[models.demo]
provider = "local"
model = "demo"
max_context_size = 100000
"""
            + "".join(
                f'[[hooks]]\nevent = "{event}"\ncommand = {json.dumps(hook)}\n'
                for event in EVENTS
            )
        )
        args = []
    return ["-p", PROMPT, *args], env


def probe(
    host: str, executable: str, check_cancelled: Callable[[], None]
) -> dict[str, str | int]:
    with (
        tempfile.TemporaryDirectory(prefix="aw-subagent-") as temp,
        Model(host) as model,
    ):
        root = Path(temp)
        args, env = configure(host, root, f"http://127.0.0.1:{model.server_port}")
        check_cancelled()
        process = subprocess.Popen(
            [executable, *args],
            cwd=root / "work",
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 40
            while True:
                check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProbeError("CLI timed out")
                try:
                    # Keep the leader PID reserved until the final group signal.
                    status = wait_child(process, min(remaining, 0.1), [])
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            try:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            finally:
                reap_children()
        if status:
            raise ProbeError(f"CLI exited with status {status}")
        if not model.overlap.is_set():
            raise ProbeError("two overlapping child requests were not observed")
        events = root / "events"
        if not events.is_file():
            raise ProbeError("no native callbacks")
        with events.open() as lines:
            return check(host, [json.loads(line) for line in lines])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=("claude", "kimi"))
    host = parser.parse_args().host
    executable = shutil.which(host)
    if not executable:
        parser.error(f"install {host} on PATH before running the probe")
    interrupted = 0

    def cancel(signum: int, _: object) -> None:
        nonlocal interrupted
        interrupted = signum

    def check_cancelled() -> None:
        if interrupted:
            raise ProbeError("interrupted")

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    status = 1
    try:
        own_children()
        result = probe(host, os.path.abspath(executable), check_cancelled)
        check_cancelled()
    except ProbeError as error:
        reason = str(error)
        if interrupted:
            reason = "interrupted"
            status = 128 + interrupted
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        reason = "probe I/O or cleanup failed"
    else:
        print(json.dumps(result))
        return 0
    failure = {
        "host": host,
        "error": reason,
        "child_identity": "unknown",
        "terminal_status": "unknown",
    }
    print(json.dumps(failure))
    return status


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--capture":
        record = project(sys.argv[2], json.load(sys.stdin))
        with Path(sys.argv[3]).open("a") as output:
            output.write(json.dumps(record) + "\n")
    else:
        sys.exit(main())
