#!/usr/bin/env python3
"""Real Tokenless Provider/CLI and linked RTK adoption through Pi; streams and shell tools are controlled fixtures."""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import short_policy

parser = argparse.ArgumentParser()
parser.add_argument("--aw", type=Path, required=True)
parser.add_argument("--root", type=Path, required=True)
parser.add_argument("--tokenless-provider", type=Path, required=True)
parser.add_argument("--tokenless-cli", type=Path, required=True)
parser.add_argument("--sec-core-provider", type=Path, required=True)
parser.add_argument("--short-policy", action="store_true")
args = parser.parse_args()
root = args.root.resolve()
root.mkdir(parents=True, exist_ok=True)
fixture = Path(__file__).resolve().parent
shutil.copyfile(fixture / "application.mjs", root / "application.mjs")
aw, tokenless, cli, scanner_provider = [str(path.resolve()) for path in
    [args.aw, args.tokenless_provider, args.tokenless_cli, args.sec_core_provider]]
node, python = shutil.which("node"), shutil.which("python3")
assert node and python


def call(command, *, env=None, input=None, cwd=None):
    actual_cwd = cwd or root
    with subprocess.Popen(command, cwd=actual_cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, env=env, start_new_session=True) as process:
        record = {"command": command, "cwd": str(actual_cwd), "pid": process.pid, "ports": [],
                  "deadline_seconds": 30, "stop": f"kill -TERM -- -{process.pid}"}
        (root / "tokenless-active-command.json").write_text(json.dumps(record))
        try:
            out, err = process.communicate(input, timeout=30)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        return process.returncode, out, err


def provider(argv, config):
    return {"protocol": "aw-provider/v1alpha2", "transport": {"type": "stdio", "location": "agent", "argv": argv},
            "timeout_ms": 4000, "max_output_bytes": 1048576, "config": config}


def check_short(case, result, state, aw, config):
    allowed = case in {"shell_allowed", "compression_adopted", "compression_recoverable_failure"}
    tool_results = [message for message in result["messages"] if message["role"] == "toolResult"]
    assert len(tool_results) == 1, (case, result)
    assert result["sideEffects"] == (["call-0"] if allowed else []), (case, result)
    assert result["beforeCalls"] == 1 and result["afterCalls"] == int(allowed), (case, result)
    scanned_path = state / "scanned.jsonl"
    scanned = [json.loads(line) for line in scanned_path.read_text().splitlines()] if scanned_path.exists() else []
    expected_scans = (["printf changed-after-check"] if case == "shell_changed_after_check"
                      else ["printf " + case] if case.startswith("shell_") else [])
    assert scanned == expected_scans, (case, scanned)
    if case == "shell_changed_after_check":
        assert result["callbackMutations"] == [{"key": "beforeToolCall", "rejected": True}], result

    failure_delivery = None
    wire_path = state / "tokenless-wire.jsonl"
    wires = [json.loads(line) for line in wire_path.read_text().splitlines()] if wire_path.exists() else []
    assert len(wires) == int(allowed), (case, wires)
    if allowed:
        wire = wires[0]
        original = wire["request"]["input"]["content"]
        output = tool_results[0]["content"][0]["text"]
        assert result["modelToolResults"][-1]["content"][0]["text"] == output, (case, result)
        if case == "compression_recoverable_failure":
            assert wire["code"] == 7 and wire["response"] is None, (case, wire)
            assert output == original and not tool_results[0].get("isError"), result
            failure_delivery = "original"
        else:
            assert tool_results[0]["details"] == {"native": True, "id": "call-0"}, result
            assert tool_results[0]["usage"]["totalTokens"] == 0, result
            assert wire["code"] == 0 and wire["response"]["result"]["disposition"] == "applied", wire
            assert output == wire["response"]["result"]["output"], (case, wire, result)
            compressed = wire["response"]["result"]
            assert compressed["recoverability"] == "lossless" and compressed["content_type"] == "json", wire
            assert compressed["applied_operations"] == ["toon"], wire
            assert len(output) < len(original), result
    checked = json.loads(subprocess.check_output(
        [aw, "config", "validate", "--config", str(config), "--json"], timeout=5))["result"]
    assert checked["policy_source_sha256"] == short_policy.digest(), checked
    return failure_delivery


results = []
legacy_cases = ["json-selected-output", "rtk-retry-rescanned-denied", "rtk-retry-allowed-post-neutral",
                "rtk-same-call-allow", "rtk-same-call-deny", "rtk-same-call-native-deny"]
for case in short_policy.SCENARIOS if args.short_policy else legacy_cases:
    state = Path(tempfile.mkdtemp(prefix="t", dir=root))
    assert len(os.fsencode(state / "state/aw.sock")) < 108, "Choose a shorter --root"
    scanner = state / "scanner"
    scanner.write_text(f'''#!{python}
import json,sys,pathlib,os
command=sys.argv[sys.argv.index('--code')+1]
with (pathlib.Path(__file__).parent/'scanned.jsonl').open('a') as output: output.write(json.dumps(command)+'\\n')
short_case=os.environ.get('PI_SHORT_CASE')
if short_case=='shell_required_failure': sys.exit(7)
denied=(short_case=='shell_denied' or
 (short_case=='shell_changed_after_check' and command=='printf changed-after-check') or
 (os.environ.get('PI_SCAN_RETRY_DENY')=='1' and 'TOKENLESS_AGENT_ID=pi' in command))
print(json.dumps({{'ok':True,'verdict':'deny' if denied else 'pass'}}))
''')
    scanner.chmod(0o700)
    cli_wrapper = short_policy.record_tokenless(state, Path(cli))
    if case == "compression_recoverable_failure":
        (state / "tokenless-fail").touch()
    document = {"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration", "metadata": {"name": "pi-tokenless"}, "spec": {
        "daemon": {"startup": "on_demand", "endpoint": "auto", "state_dir": str(state / "state")},
        "execution": {"guarantee": "native_hook", "default_event_budget_ms": 10000},
        "audit": {"enabled": True, "payload": "metadata_only"},
        "agents": {"pi": {"adapter": "pi", "argv": [node, str(root / "application.mjs")]}},
        "providers": {
            "scan": provider([scanner_provider, "--cli", str(scanner), "--socket", str(state / "unused-scanner.sock")],
                             {"version": 1, "mode": "block", "tools": {
                                 name: {"language": "bash", "input_pointer": "/command"} for name in ["bash", "test"]}}),
            "tokenless": provider([tokenless, "--cli", str(cli_wrapper), "--data-dir", str(state / "tokenless")], {"version": 1}),
            "record": {"transport": {"type": "stdio", "location": "agent", "argv": [python, str(fixture / "policy.py"), str(state), "normal"]},
                       "timeout_ms": 2000, "max_output_bytes": 32},
        },
        "events": {
            "tool.before": {"enabled": True, "required": True, "steps": [
                {"id": "scan", "provider": "scan", "operation": "scan_code", "effects": ["observe", "block"], "on_error": "block"}]},
            "tool.after": {"enabled": True, "required": True, "steps": [
                {"id": "record", "provider": "record", "effects": ["observe"], "on_error": "report"},
                {"id": "compress", "provider": "tokenless", "operation": "post_tool", "effects": ["replace_result"], "on_error": "report"}]},
        }}}
    same_call = case.startswith("rtk-same-call-")
    if same_call:
        document["spec"]["events"]["tool.before"]["steps"].insert(0,
            {"id":"rewrite", "provider":"tokenless", "operation":"pre_tool", "effects":["replace_input"], "on_error":"block"})
    elif case != "json-selected-output":
        document["spec"]["events"]["tool.before"]["steps"].append(
            {"id": "rewrite", "provider": "tokenless", "operation": "pre_tool", "effects": ["block"], "on_error": "report"})
    config = state / "aw.json"
    if args.short_policy:
        config = short_policy.write(document, state, {
            "shell_scan": {"provider": "scan", "version": "0.2.4"},
            "tool_output_compression": {"provider": "tokenless", "version": "0.2.4"},
        })
    else:
        config.write_text(json.dumps(document))
    env = {**os.environ, "PI_TEST_ROOT": str(state), "PI_METADATA": "1", "TOKENLESS_STATS_ENABLED": "0", "TOKENLESS_SLS_ENABLED": "0",
           "PATH": os.pathsep.join(["/usr/bin", "/bin"])}
    if args.short_policy:
        env.update(PI_SHORT_CASE=case, PI_PRETTY_JSON="1", PI_COMMAND="printf " + case)
        if case.startswith("shell_"):
            env["PI_TOOL_NAME"] = "bash"
        if case == "shell_changed_after_check":
            # The application rewrite is rechecked; replacing the installed AW
            # callback to bypass that recheck is explicitly unsupported.
            env.update(PI_SHORT_CHANGE="1", PI_LATE_CALLBACK="beforeToolCall")
    elif case == "json-selected-output":
        # The custom test tool records this command and returns controlled JSON.
        env.update(PI_PRETTY_JSON="1", PI_COMMAND="printf fixture")
    else:
        env.update(PI_TOOL_NAME="bash", PI_COMMAND="git status", PI_TOKENLESS_RETRY="1")
        if same_call: env.pop("PI_TOKENLESS_RETRY", None)
        if case == "rtk-same-call-native-deny": env["PI_NATIVE_REWRITE_DENY"] = "1"
        if case in {"rtk-retry-rescanned-denied", "rtk-same-call-deny"}:
            env["PI_SCAN_RETRY_DENY"] = "1"
        else:
            env["PI_PRETTY_JSON"] = "1"
    try:
        code, out, err = call([aw, "run", "--config", str(config), "--agent", "pi"], env=env,
                              cwd=state)
        (state / "run.stdout").write_text(out)
        (state / "run.stderr").write_text(err)
        assert code == 0, (case, code, err)
        result = json.loads(out)
        tool_results = [message for message in result["messages"] if message["role"] == "toolResult"]
        failure_delivery = None
        if args.short_policy:
            failure_delivery = check_short(case, result, state, aw, config)
        elif case == "json-selected-output":
            assert tool_results[0]["isError"] is False, (case, tool_results[0], err)
            scanned = [json.loads(line) for line in (state / "scanned.jsonl").read_text().splitlines()]
            assert scanned == result["executedCommands"] == [env["PI_COMMAND"]]
            output = tool_results[0]["content"][0]["text"]
            assert len(output) < len(result["prettyJson"]), (len(output), len(result["prettyJson"]), err)
            wires = [json.loads(line) for line in (state / "tokenless-wire.jsonl").read_text().splitlines()]
            selected = [wire for wire in wires if wire["request"]["operation"] == "post_tool"]
            assert len(selected) == 1 and selected[0]["code"] == 0
            assert selected[0]["request"]["input"]["content"] == result["prettyJson"]
            assert selected[0]["response"]["result"]["disposition"] == "applied"
            assert output == selected[0]["response"]["result"]["output"]
            assert result["modelToolResults"][-1]["content"][0]["text"] == output
            assert tool_results[0]["details"] == {"native": True, "id": "call-0"}
            assert tool_results[0]["usage"]["totalTokens"] == 0
        elif same_call:
            assert len(tool_results) == 1, (case, result)
            scanned = [json.loads(line) for line in (state / "scanned.jsonl").read_text().splitlines()]
            assert len(scanned) == 1 and "TOKENLESS_AGENT_ID=pi" in scanned[0], scanned
            denied = case != "rtk-same-call-allow"
            assert bool(result["sideEffects"]) != denied, (case, result, err)
            assert tool_results[0]["isError"] == denied, (case, result, err)
            if not denied:
                assert result["executedCommands"] == scanned
                assert result["beforeCalls"] == result["afterCalls"] == 1
                wires = [json.loads(line) for line in (state / "tokenless-wire.jsonl").read_text().splitlines()]
                selected = [wire for wire in wires if wire["request"]["operation"] == "post_tool"]
                assert len(selected) == 1
                assert selected[0]["request"]["input"]["output_optimization"] == "rtk"
        else:
            assert len(tool_results) == 2
            assert tool_results[0]["isError"] is True
            guidance = tool_results[0]["content"][0]["text"]
            prefix = "[tokenless:rewrite] Retry this tool with arguments: "
            assert guidance.startswith(prefix), (case, guidance, err)
            retry = json.loads(guidance[len(prefix):])["command"]
            words = shlex.split(retry)
            assert [cli, "rtk"] in [words[i:i + 2] for i in range(len(words))], retry
            assert "TOKENLESS_AGENT_ID=pi" in retry
            scanned = [json.loads(line) for line in (state / "scanned.jsonl").read_text().splitlines()]
            assert scanned == ["git status", retry], scanned
            if case == "rtk-retry-rescanned-denied":
                assert not result["sideEffects"] and not result["executedCommands"]
                assert tool_results[1]["isError"] is True
            else:
                assert result["executedCommands"] == [retry]
                assert tool_results[1]["isError"] is False
                assert tool_results[1]["content"][0]["text"] == result["prettyJson"]
                assert result["modelToolResults"][-1]["content"][0]["text"] == result["prettyJson"]
                wires = [json.loads(line) for line in (state / "tokenless-wire.jsonl").read_text().splitlines()]
                selected = [wire for wire in wires if wire["request"]["operation"] == "post_tool"]
                assert len(selected) == 1 and selected[0]["code"] == 0
                assert selected[0]["request"]["input"]["output_optimization"] == "rtk"
                assert selected[0]["request"]["input"]["content"] == result["prettyJson"]
                assert selected[0]["response"]["result"]["disposition"] == "passthrough"
                assert selected[0]["response"]["result"]["output"] == result["prettyJson"]
                assert result["afterCalls"] == 1
        code, out, err = call([aw, "service", "status", "--config", str(config)])
        assert code == 0, err
        status = json.loads(out)["result"]
        assert status["bindings"] == 0 and status["events"] == 0
        audits = []
        for chain in (state / "state/journal").glob("*.jsonl"):
            code, out, err = call([aw, "request", "--socket", str(state / "state/aw.sock")],
                                  input=json.dumps({"method": "audit", "key": chain.stem}))
            assert code == 0, err
            audit = json.loads(out)["result"]
            assert audit["terminal"] is True
            audits.append(audit)
        assert audits
        (state / "verified-audits.json").write_text(json.dumps(audits, indent=2))
        evidence = {"case": case, "passed": True, "artifacts": str(state)}
        if args.short_policy:
            evidence["policy_sha256"] = short_policy.digest()
            if failure_delivery is not None:
                evidence["failure_delivery"] = failure_delivery
        results.append(evidence)
    finally:
        code, out, err = call([aw, "service", "stop", "--config", str(config)])
        assert code == 0, err
        deadline = time.monotonic() + 5
        while (state / "state/aw.sock").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not (state / "state/aw.sock").exists()
report_name = "tokenless-short-policy-results.json" if args.short_policy else "tokenless-smoke-results.json"
(root / report_name).write_text(json.dumps(results, indent=2))
print(json.dumps(results, indent=2))
