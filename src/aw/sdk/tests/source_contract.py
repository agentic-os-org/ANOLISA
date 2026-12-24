"""End-to-end contract for framework-free language-level Hook Sources."""

import json
from pathlib import Path
import subprocess
import tempfile

from contract_harness import exchange, policy_config, policy_event, serve


def run(binary: str, command: list[str], root: Path, environment: dict[str, str]) -> None:
    case = root / "language-source"
    case.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="aws-", dir="/tmp") as state_dir:
        state = Path(state_dir) / "s"
        state.mkdir(mode=0o700)
        provider = case / "source_policy.py"
        provider.write_text(
            """import json, sys
from pathlib import Path
r = json.load(sys.stdin)
out = {'api_version': r['api_version'], 'request_id': r['request_id'], 'status': 'ok'}
if r['method'] == 'describe':
    out['operations'] = [
        {'name': 'check', 'events': ['input.submit', 'tool.before'], 'effects': ['observe', 'block']},
        {'name': 'record', 'events': ['tool.after'], 'effects': ['observe']},
    ]
elif r['method'] == 'invoke':
    event = r['event']
    entry = {'event': event['name']}
    if event['name'] == 'input.submit':
        entry['text'] = event['input']['text']
    else:
        entry['tool'] = event['tool']['name']
        entry['input'] = event['tool']['input']
        if event['name'] == 'tool.after':
            entry['result'] = event['tool']['result']
    with Path(r['config']['log']).open('a') as f:
        f.write(json.dumps(entry, sort_keys=True) + '\\n')
    deny = (
        event.get('input', {}).get('text') == 'deny'
        or event.get('tool', {}).get('input', {}).get('command') == 'deny'
    )
    out['input_digest'] = r['input_digest']
    out['effects'] = [{'type': 'block', 'reason_code': 'policy_denied'}] if deny else []
print(json.dumps(out))
"""
        )
        log_path = case / "events.jsonl"
        config = policy_config(
            "language-source-sdk", state, provider, {"log": str(log_path)},
            {
                event: policy_event("policy", observe=event == "tool.after")
                for event in ("input.submit", "tool.before", "tool.after")
            },
        )
        endpoint = state / "aw.sock"
        with serve(binary, case / "source.json", config, endpoint, case / "service.log"):
            result = subprocess.run(
                [*command, str(endpoint), str(case / "missing.sock"), str(Path(binary).resolve())],
                cwd=case,
                env=environment,
                text=True,
                capture_output=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            status = exchange(endpoint, None, {"method": "status"})
            assert status["result"]["bindings"] == 0, status
            observed = [json.loads(line) for line in log_path.read_text().splitlines()]
            expected = [
                {"event": "tool.before", "input": {}, "tool": "pendingTool"},
                *([{"event": "tool.before", "input": {}, "tool": "chunks"}] * 2),
                {"event": "input.submit", "text": "draft"},
                *[
                    entry
                    for _ in range(2)
                    for entry in (
                        {"event": "tool.before", "input": {"command": "draft"}, "tool": "readTool"},
                        {
                            "event": "tool.after",
                            "input": {"command": "draft"},
                            "result": ["draft"],
                            "tool": "readTool",
                        },
                    )
                ],
                {"event": "input.submit", "text": "deny"},
                {"event": "input.submit", "text": "allow-then-deny-tool"},
                {"event": "tool.before", "input": {"command": "deny"}, "tool": "shell"},
                {"event": "input.submit", "text": "allow-all"},
                {"event": "tool.before", "input": {"command": "echo"}, "tool": "shell"},
                {
                    "event": "tool.after",
                    "input": {"command": "echo"},
                    "result": "ran:echo",
                    "tool": "shell",
                },
                {"event": "tool.before", "input": {"command": "boom"}, "tool": "shell"},
                {"event": "tool.before", "input": {"mode": "early"}, "tool": "stream"},
                {"event": "tool.before", "input": {"mode": "full"}, "tool": "stream"},
                {
                    "event": "tool.after",
                    "input": {"mode": "full"},
                    "result": ["part-1", "part-2"],
                    "tool": "stream",
                },
                *[
                    entry
                    for _ in range(2)
                    for entry in (
                        {"event": "tool.before", "input": {"command": "held"}, "tool": "pausedTool"},
                        {
                            "event": "tool.after",
                            "input": {"command": "held"},
                            "result": "held",
                            "tool": "pausedTool",
                        },
                    )
                ],
                {"event": "tool.before", "input": {"command": "deny"}, "tool": "shell"},
                {"event": "input.submit", "text": "drain-input"},
            ]
            if Path(command[0]).name == "node":
                expected.append({"event": "tool.before", "input": {}, "tool": "pendingFactory"})
            assert observed == expected, observed
