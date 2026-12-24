"""Exercise interrupted events and control reserves with installed language SDKs."""

from pathlib import Path
import subprocess

from contract_harness import exchange, policy_config, policy_event, serve


def run(binary: str, command: list[str], root: Path, environment: dict[str, str]) -> None:
    state = root / "event-state"
    state.mkdir(mode=0o700)
    provider = root / "event-policy.py"
    provider.write_text("""import json, os, sys, time
from pathlib import Path
r = json.load(sys.stdin)
out = {'api_version':r['api_version'],'request_id':r['request_id'],'status':'ok'}
if r['method'] == 'describe':
    out['operations'] = [{'name':'check','events':['tool.before'],'effects':['observe','block']}]
elif r['method'] == 'invoke':
    with Path(r['config']['calls']).open('a') as f: f.write(r['event']['tool']['call_id']+'\\n')
    if r['event']['tool']['input'].get('slow'):
        pid_file = Path(r['config']['pid'])
        staged = pid_file.with_suffix('.tmp')
        staged.write_text(str(os.getpid()))
        staged.replace(pid_file)
        time.sleep(15)
    out['input_digest'] = r['input_digest']
    out['effects'] = []
print(json.dumps(out))
""")
    config = policy_config(
        "event-cleanup", state, provider,
        {"calls": str(root / "event-calls"), "pid": str(root / "event-pid")},
        {"tool.before": policy_event("first", "second")},
        budget_ms=20000, timeout_ms=18000,
    )
    config["spec"]["daemon"]["limits"] = {"connections": 1, "events": 1}
    endpoint = state / "aw.sock"
    with serve(binary, root / "events.json", config, endpoint, root / "events.log"):
        rounds = 12
        result = subprocess.run(
            [*command, str(endpoint), str(root), str(rounds)],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        status = exchange(endpoint, None, {"method": "status"})["result"]
        assert status["bindings"] == 0
        assert status["resources"]["rejection_reasons"].get("connection_limit", 0) == 0
        expected = ["partial", "complete", "complete"]
        for attempt in range(rounds):
            for outcome in ("cancelled", "aborted"):
                call = f"{outcome}-{attempt}"
                expected.extend([call, f"fresh-{call}", f"fresh-{call}"])
        expected.extend(["scope-close", "mismatch", "next-task", "next-task"])
        assert (root / "event-calls").read_text().splitlines() == expected
