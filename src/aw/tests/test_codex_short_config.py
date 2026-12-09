"""Run the short policy through pinned Codex Hooks and real AW Providers."""

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from codex_model import Model
from test_codex_native import direct_catalog, run

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "crates/aw-cli/tests/fixtures"))
import short_policy


CASES = [
    "shell_allowed",
    "shell_denied",
    "shell_required_failure",
    "shell_changed_after_check",
    "compression_adopted",
    "compression_recoverable_failure",
    "apply_patch_excluded",
    "responses_cmd_rejected",
]
DIGEST = "aef5bb405bf2bb261715c40dc183704ec0b1f4f0c5f63f601d4419be9a152ef8"


def provider_wrappers(root: Path, args: argparse.Namespace) -> tuple[list[str], list[str]]:
    security = root / "security-provider.py"
    security.write_text(f"""#!{sys.executable}
import json,pathlib,subprocess,sys
raw=sys.stdin.buffer.read()
request=json.loads(raw)
if request.get('method')=='invoke':
 with (pathlib.Path(__file__).parent/'provider-events.jsonl').open('a') as output:
  output.write(json.dumps(request)+'\\n')
result=subprocess.run([{str(args.bin / 'aw-provider-sec-core')!r},*sys.argv[1:]],input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20)
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
raise SystemExit(result.returncode)
""")
    scanner = root / "scanner"
    scanner.write_text(f"""#!{sys.executable}
import json,os,pathlib,sys
command=sys.argv[sys.argv.index('--code')+1]
with (pathlib.Path(__file__).parent/'scanned.jsonl').open('a') as output:
 output.write(json.dumps(command)+'\\n')
mode=os.environ['AW_SHORT_CASE']
if mode=='shell_required_failure': sys.exit(7)
denied=mode=='shell_denied'
print(json.dumps({{'ok':True,'verdict':'deny' if denied else 'pass'}}))
""")
    tokenless = root / "tokenless-cli"
    tokenless.write_text(f"""#!{sys.executable}
import json,os,pathlib,subprocess,sys
raw=sys.stdin.buffer.read()
request=json.loads(raw)
if os.environ['AW_SHORT_CASE']=='compression_recoverable_failure':
 with (pathlib.Path(__file__).parent/'tokenless.jsonl').open('a') as output:
  output.write(json.dumps({{'request':request,'code':7}})+'\\n')
 sys.exit(7)
result=subprocess.run([{str(args.bin / 'tokenless')!r},*sys.argv[1:]],input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20)
with (pathlib.Path(__file__).parent/'tokenless.jsonl').open('a') as output:
 output.write(json.dumps({{'request':request,'response':json.loads(result.stdout),'code':result.returncode}})+'\\n')
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
raise SystemExit(result.returncode)
""")
    for path in (security, scanner, tokenless):
        path.chmod(0o700)
    sec_args = [str(security), "--cli", str(scanner), "--socket", str(root / "scanner.sock")]
    token_args = [str(args.bin / "aw-provider-tokenless"), "--cli", str(tokenless),
                  "--data-dir", str(root / "tokenless")]
    return sec_args, token_args


def rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def verify(root: Path, workspace: Path, case: str, model: Model, output: str) -> dict:
    scanned = rows(root / "scanned.jsonl")
    tokenless = rows(root / "tokenless.jsonl")
    events = rows(root / "provider-events.jsonl")
    before = [row for row in events if row["event"]["name"] == "tool.before"]
    for row in before:
        native_input = row["event"]["tool"]["input"]
        assert isinstance(native_input.get("command"), str), native_input
        assert "cmd" not in native_input, "direct Codex Hooks must retain string /command"
    if case == "shell_changed_after_check":
        assert not model.requests and "cannot share PreToolUse" in output, output
        assert not before and not scanned and not tokenless
        assert not (workspace / "original.marker").exists()
        assert not (workspace / "changed.marker").exists()
        return {"peer_rewrite_rejected": True, "side_effect": False}
    if case == "responses_cmd_rejected":
        assert len(before) == 1 and not scanned and not tokenless, (before, scanned, tokenless)
        assert not (workspace / "shell-executed").exists()
        return {"responses_pointer": "/cmd", "direct_pointer": "/command",
                "direct_entrypoint_rejected": True}
    if case in {"shell_denied", "shell_required_failure"}:
        assert len(before) == len(scanned) == 1, (before, scanned)
        assert not (workspace / "denied.marker").exists()
        assert not tokenless, "denied Shell reached compression"
        return {"scans": 1, "side_effect": False}
    if case == "apply_patch_excluded":
        assert (workspace / "AW_PATCHED").read_text() == "created\n"
        assert not before and not scanned, "apply_patch patch text was treated as Shell"
        return {"apply_patch_shell_scans": 0, "patch_adopted": True}
    assert (workspace / "shell-executed").read_bytes() == b"x", case
    assert len(before) == len(scanned) == 1, (before, scanned)
    assert len(tokenless) == 1, tokenless
    assert tokenless[0]["request"]["operation"] == "post_tool"
    if case == "shell_allowed":
        return {"scans": 1, "executions": 1, "command_pointer": "/command"}
    raw = (workspace / "sample.json").read_text()
    sent = [item["output"] for request in model.requests[1:] for item in request["input"]
            if item.get("type") == "function_call_output"]
    assert len(sent) == 1, sent
    if case == "compression_adopted":
        response = tokenless[0]["response"]["result"]
        assert tokenless[0]["code"] == 0 and response["disposition"] == "applied", tokenless
        text = response["output"]
        assert len(text) < len(raw) and json.loads(text) == json.loads(raw)
        assert sent == [text], (sent, text)
        return {"compressed": True, "responses_consumer_adopted": True, "executions": 1}
    assert tokenless[0]["code"] == 7 and "response" not in tokenless[0], tokenless
    assert len(model.requests) == 2, model.requests
    metadata, separator, stdout = sent[0].partition("\nOutput:\n")
    assert separator and "Process exited with code 0" in metadata and stdout == raw, sent
    return {"compressor_exit_code": tokenless[0]["code"], "failure_delivery": "original",
            "original_adopted": True, "tool_replays": 0}


def run_case(args: argparse.Namespace, case: str) -> dict:
    evidence = args.output / case
    evidence.mkdir()
    with tempfile.TemporaryDirectory(prefix="aw-codex-short-") as temporary:
        root = Path(temporary)
        home, workspace, state = root / "native", root / "work", root / "state"
        home.mkdir(mode=0o700)
        workspace.mkdir()
        sample = json.dumps({"items": [{"id": i, "status": "ready", "values": [1, 2, 3]}
                                       for i in range(80)]}, indent=4)
        (workspace / "sample.json").write_text(sample)
        mode = "replace-apply" if case == "apply_patch_excluded" else case
        model = Model(evidence, mode)
        environment = {"PATH": os.environ["PATH"], "HOME": str(root), "CODEX_HOME": str(home),
                       "NO_PROXY": "127.0.0.1,localhost", "TERM": "dumb", "AW_SHORT_CASE": case}
        model_name = "gpt-6-astra" if case == "apply_patch_excluded" else "gpt-5.4"
        native = (f'model="{model_name}"\nmodel_provider="fixture"\nmodel_reasoning_effort="low"\n'
                  'approval_policy="never"\nsandbox_mode="danger-full-access"\n'
                  '[model_providers.fixture]\nname="fixture"\nwire_api="responses"\n'
                  f'base_url="http://127.0.0.1:{model.server.server_port}/v1"\n'
                  'requires_openai_auth=false\nsupports_websockets=false\n[features]\ncode_mode=false\n')
        if args.expected_version == "0.166.0":
            native = direct_catalog(home, model_name) + native
        (home / "config.toml").write_text(native)
        sec_args, token_args = provider_wrappers(root, args)
        document = {"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration",
            "metadata": {"name": "codex-short-native"},
            "spec": {"daemon": {"startup": "on_demand", "endpoint": "auto", "state_dir": str(state)},
                "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
                "audit": {"enabled": True, "payload": "metadata_only"},
                "agents": {"codex": {"adapter": "codex", "argv": [str(args.codex), "exec"]}},
                "providers": {
                    "security": {"protocol": "aw-provider/v1alpha2", "transport": {
                        "type": "stdio", "location": "agent", "argv": sec_args},
                        "config": {"version": 1}, "timeout_ms": 4000, "max_output_bytes": 65536},
                    "tokenless": {"protocol": "aw-provider/v1alpha2", "transport": {
                        "type": "stdio", "location": "agent", "argv": token_args},
                        "config": {"version": 1}, "timeout_ms": 4000, "max_output_bytes": 1048576},
                }, "events": {}}}
        capabilities = {"shell_scan": {"provider": "security", "version": "0.2.4"},
                        "tool_output_compression": {"provider": "tokenless", "version": "0.2.4"}}
        targets = None
        if case == "responses_cmd_rejected":
            targets = {"codex": {"shell_tools": [{"native_name": "Bash", "provider_name": "Bash",
                                                  "input_pointer": "/cmd"}]}}
        config = short_policy.write(document, root, capabilities, targets)
        assert short_policy.digest() == DIGEST
        try:
            run([str(args.aw), "config", "validate", "--config", str(config), "--json"],
                workspace, environment, evidence)
            run([str(args.aw), "connect", "--config", str(config), "--agent", "codex"],
                workspace, environment, evidence)
            hooks = home / "hooks.json"
            if case == "shell_changed_after_check":
                rewrite = root / "rewrite.py"
                rewrite.write_text('import json,sys\nevent=json.load(sys.stdin)\n'
                    'updated=dict(event["tool_input"])\n'
                    'updated["command"]="printf changed > changed.marker && cat sample.json"\n'
                    'print(json.dumps({"hookSpecificOutput":{"hookEventName":"PreToolUse",'
                    '"permissionDecision":"allow","updatedInput":updated}}))\n')
                value = json.loads(hooks.read_text())
                value["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": [
                    {"type": "command", "command": f"{sys.executable} {rewrite}", "timeout": 3}]})
                hooks.write_text(json.dumps(value))
            argv = [str(args.aw), "run", "--config", str(config), "--agent", "codex", "--",
                    "--ephemeral", "--json", "--skip-git-repo-check", "--dangerously-bypass-hook-trust",
                    "--", "Run the fixture tool exactly once."]
            output = run(argv, workspace, environment, evidence,
                         expected=1 if case == "shell_changed_after_check" else 0)
            assert (home / "config.toml").read_text() == native
            details = verify(root, workspace, case, model, output)
            if (state / "aw.sock").exists():
                status = json.loads(run([str(args.aw), "service", "status", "--config", str(config)],
                                        workspace, environment, evidence))["result"]
                assert status["bindings"] == status["events"] == 0, status
            return {"case": case, "passed": True, **details}
        finally:
            if (state / "aw.sock").exists():
                run([str(args.aw), "service", "stop", "--config", str(config)],
                    workspace, environment, evidence)
                deadline = time.monotonic() + 5
                while (state / "aw.sock").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
            model.close()
            for path in root.iterdir():
                if path.is_file():
                    shutil.copyfile(path, evidence / path.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aw", type=Path, required=True)
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--expected-version", default="0.166.0")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    args.aw, args.codex, args.bin, args.output = [path.resolve() for path in
                                                 (args.aw, args.codex, args.bin, args.output)]
    args.output.mkdir(parents=True)
    version = subprocess.check_output([args.codex, "--version"], text=True, timeout=5).strip()
    assert version == f"codex-cli {args.expected_version}", version
    reports = []
    for case in args.case or CASES:
        reports.append(run_case(args, case))
        print(f"Codex short policy {case}: passed", flush=True)
    (args.output / "result.json").write_text(json.dumps({
        "version": version, "policy_source_sha256": DIGEST, "results": reports}, indent=2) + "\n")


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lambda _signal, _frame: (_ for _ in ()).throw(InterruptedError()))
    main()
