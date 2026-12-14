"""Pinned real dsh headless CLI, Providers and Tokenless with deterministic model/scanner/RTK."""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

CASES = [
    "allow",
    "security-deny",
    "security-error",
    "native-deny",
    "input-approval-allow",
    "input-approval-reject",
    "native-bypass",
    "native-override",
    "compress",
    "tool-error",
    "parallel",
    "nested-deny",
    "retry-denied",
    "retry-allowed",
    "post-content",
    "post-value",
    "post-block",
    "finalizer",
    "cancel",
    "pii-clean",
    "pii-input-deny",
    "pii-output-replace",
    "final-pii-deny",
    "final-pii-replace",
    "final-pii-error",
    "pii-backend-error",
    "pii-bash-mask",
    "pii-bash-divergent",
    "pii-cordis-sdk",
    "submit-allow",
    "submit-deny",
    "submit-error",
]
SECRET = "sk-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP"


def rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def provider_audit(state: Path) -> Iterator[dict]:
    """Keep only Provider timing and outcome metadata from the service journal."""
    for path in sorted((state / "state/journal").glob("*.jsonl")):
        with path.open("rb") as stream:
            for number, line in enumerate(stream, 1):
                # FileJournal terminates each record with LF. A partial write can split UTF-8.
                if not line.endswith(b"\n"):
                    print(
                        f"WARNING: {path.name}:{number}: incomplete journal record",
                        file=sys.stderr,
                    )
                    break
                record = json.loads(line)["record"]
                if (
                    record.get("kind") != "provider"
                    or record.get("phase") != "completed"
                ):
                    continue
                call = record["call"]
                yield {
                    "step_id": call["step_id"],
                    "provider": call["provider"],
                    "method": call["method"],
                    "elapsed_ms": call["elapsed_ms"],
                    "status": record["status"],
                    "failure": record["failure"],
                    "failure_detail": record["failure_detail"],
                    "failure_action": record["failure_action"],
                    "policy_block": record["policy_block"],
                }


def archive_evidence(state: Path, evidence: Path) -> None:
    for path in state.iterdir():
        if path.is_file():
            shutil.copyfile(path, evidence / path.name)
    with (evidence / "provider-audit.jsonl").open("w") as output:
        for call in provider_audit(state):
            print(json.dumps(call), file=output)


def call(argv: list[str], cwd: Path, env: dict, *, cancel: bool = False) -> tuple[int, str, str]:
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as child:
        try:
            with (cwd / "processes.jsonl").open("a") as stream:
                stream.write(
                    json.dumps(
                        {
                            "command": argv,
                            "cwd": str(cwd),
                            "pid": child.pid,
                            "pgid": child.pid,
                            "ports": [],
                            "timeout_seconds": 60,
                            "stop": f"kill -TERM -- -{child.pid}",
                        }
                    )
                    + "\n"
                )
            if cancel:
                deadline = time.monotonic() + 40
                while not (cwd / "tool-started").exists() and child.poll() is None:
                    if time.monotonic() > deadline:
                        raise TimeoutError("headless tool did not start")
                    time.sleep(0.05)
                if (cwd / "tool-started").exists():
                    os.kill(child.pid, signal.SIGTERM)
            stdout, stderr = child.communicate(timeout=60)
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
    return child.returncode, stdout, stderr


def configuration(state: Path, args: argparse.Namespace, case: str, model: Path) -> dict:
    python = sys.executable
    bin_dir = state / "bin"
    bin_dir.mkdir()
    rtk = bin_dir / "rtk"
    rtk.write_text(
        "#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'rtk 0.49.0'; elif [ \"$1\" = rewrite ]; then printf 'rtk %s\\n' \"$2\"; else exit 99; fi\n"
    )
    rtk.chmod(0o700)
    scanner = state / "scanner"
    scanner.write_text(
        f"""#!{python}
import json,sys,pathlib,os
mode=os.environ['AW_DSH_TEST_CASE']
if 'scan-prompt' in sys.argv:
 text=sys.stdin.read()
 with (pathlib.Path(__file__).parent/'prompt-scanned.jsonl').open('a') as output:
  output.write(json.dumps(text)+'\\n')
 if mode=='submit-error': sys.exit(7)
 denied=mode=='submit-deny'
 print(json.dumps({{'schema_version':'1.0','ok':not denied,
  'verdict':'deny' if denied else 'pass','input_truncated':False,
  'input_bytes_scanned':len(text.strip().encode()),'degraded':False,
  'layers_failed':[],'layer_results':[{{'layer':'rule_engine'}}]}}))
 sys.exit(0)
if 'scan-pii' in sys.argv:
 with (pathlib.Path(__file__).parent/'scanner-node-options.jsonl').open('a') as output:
  output.write(json.dumps(os.environ.get('NODE_OPTIONS'))+'\\n')
 text=sys.stdin.read()
 source=sys.argv[sys.argv.index('--source')+1]
 with (pathlib.Path(__file__).parent/'pii-scanned.jsonl').open('a') as output:
  output.write(json.dumps({{'source':source,'text':text}})+'\\n')
 if mode in ('pii-backend-error','final-pii-error') and source=='tool_output': sys.exit(7)
 risk={SECRET!r} in text
 report={{'ok':True,'verdict':'deny' if risk else 'pass',
  'summary':{{'source':source,'truncated':False,'bytes_scanned':len(text.encode()),'ruleset_id':'fixture'}}}}
 if '--redact-output' in sys.argv and risk: report['redacted_text']=text.replace({SECRET!r},'[MASKED]')
 print(json.dumps(report))
 sys.exit(0)
command=sys.argv[sys.argv.index('--code')+1]
with (pathlib.Path(__file__).parent/'scanned.jsonl').open('a') as output: output.write(json.dumps(command)+'\\n')
if mode in ('security-error','shell_required_failure'): sys.exit(7)
denied=command=='forbidden' or mode in ('native-override','shell_denied') or (mode=='shell_changed_after_check' and 'late.marker' in command) or (mode=='retry-denied' and 'TOKENLESS_AGENT_ID=' in command)
print(json.dumps({{'ok':True,'verdict':'deny' if denied else 'pass'}}))
"""
    )
    scanner.chmod(0o700)
    wrapper = state / "tokenless-cli"
    wrapper.write_text(
        f"""#!{python}
import json,pathlib,subprocess,sys,os
raw=sys.stdin.buffer.read()
request=json.loads(raw)
mode=os.environ['AW_DSH_TEST_CASE']
if mode=='compression_recoverable_failure':
 with (pathlib.Path(__file__).parent/'tokenless.jsonl').open('a') as output:
  output.write(json.dumps({{'request':request,'code':7}})+'\\n')
 sys.exit(7)
result=subprocess.run([{str(args.bin / 'tokenless')!r},*sys.argv[1:]],input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20)
try: response=json.loads(result.stdout)
except ValueError: response=None
with (pathlib.Path(__file__).parent/'tokenless.jsonl').open('a') as output:
 output.write(json.dumps({{'request':request,'response':response,'stdout':result.stdout.decode(),'stderr':result.stderr.decode(),'code':result.returncode}})+'\\n')
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
raise SystemExit(result.returncode)
"""
    )
    wrapper.chmod(0o700)
    patch = state / "fixture.patch.json"
    patch.write_text(
        json.dumps(
            [
                {"id": "llm-deepseek", "disabled": True},
                {"id": "session-title-llm", "disabled": True},
                {"insert": [{"id": "aw-native-fixture", "name": model.as_uri()}]},
            ]
        )
    )

    def provider(argv: list[str], config: dict) -> dict:
        return {
            "protocol": "aw-provider/v1alpha2",
            "config": config,
            "transport": {"type": "stdio", "location": "agent", "argv": argv},
            "timeout_ms": 4000,
            "max_output_bytes": 1048576,
        }

    tools = {
        name: {"language": "bash", "input_pointer": "/command"}
        for name in ("execute_shell_command", "aw_inner", "bash")
    }
    before = [
        {
            "id": "security",
            "provider": "security",
            "operation": "scan_code",
            "effects": ["observe", "block"],
            "on_error": "block",
        }
    ]
    if case.startswith("pii-"):
        before.insert(0, {
            "id": "pii-input", "provider": "security", "operation": "scan_tool_input",
            "effects": ["observe", "block"], "on_error": "block",
        })
    if case.startswith("retry-"):
        before.append(
            {
                "id": "retry",
                "provider": "tokenless",
                "operation": "pre_tool",
                "effects": ["block"],
                "on_error": "report",
            }
        )
    after = [{
        "id": "compress", "provider": "tokenless", "operation": "post_tool",
        "effects": ["replace_result"], "on_error": "report",
    }]
    if case.startswith("pii-") or case == "final-pii-replace":
        after = [{
            "id": "pii-output", "provider": "security", "operation": "scan_tool_output",
            "effects": ["observe", "replace_result"], "on_error": "report",
        }]
    if case in {"pii-backend-error", "pii-bash-mask", "pii-bash-divergent", "pii-cordis-sdk"}:
        after[0]["on_error"] = "withhold_result"
    events = {
        "tool.before": {"enabled": True, "steps": before},
        "tool.after": {"enabled": True, "steps": after},
    }
    if case.startswith("final-pii-"):
        events["security.violation"] = {"enabled": True, "steps": [{
            "id": "final-check", "provider": "security",
            "operation": "check_final_tool_output",
            "effects": ["observe", "block"], "on_error": "block",
        }]}
    if case.startswith("submit-"):
        events["input.submit"] = {"enabled": True, "steps": [{
            "id": "prompt", "provider": "security", "operation": "scan_prompt",
            "effects": ["observe", "block"], "on_error": "block",
        }]}
    document = {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": "deepseek-native"},
        "spec": {
            "daemon": {
                "startup": "on_demand",
                "endpoint": "auto",
                "state_dir": str(state / "state"),
            },
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 10000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {
                "dsh": {
                    "adapter": "deepseek-harness",
                    "argv": [
                        str(args.npm / "node_modules/.bin/dsh"),
                        "--profile",
                        "headless",
                        "--patch",
                        str(patch),
                        "--json",
                        "AW native acceptance",
                    ],
                }
            },
            "providers": {
                "security": provider(
                    [
                        str(args.bin / "aw-provider-sec-core"),
                        "--cli",
                        str(scanner),
                        "--socket",
                        str(state / "scanner.sock"),
                    ],
                    {"version": 1, "mode": "block", "tools": tools,
                     **({"prompt": {"mode": "block", "scan_mode": "fast"}}
                        if case.startswith("submit-") else {}),
                     **({"pii": {"input_mode": "block", "output_mode": "mask" if case.startswith("pii-bash-") or case == "pii-cordis-sdk" else "replace_result"}}
                        if case.startswith("pii-") or case.startswith("final-pii-") else {})},
                ),
                "tokenless": provider(
                    [
                        str(args.bin / "aw-provider-tokenless"),
                        "--cli",
                        str(wrapper),
                        "--data-dir",
                        str(state / "tokenless"),
                    ],
                    {"version": 1},
                ),
            },
            "events": events,
        },
    }

    if case == "compress":
        del document["spec"]["providers"]["security"]
        del events["tool.before"]
        events["tool.after"]["required"] = True
    return document


def verify_native_bash_compression(state: Path, results: list, tokenless: list) -> None:
    assert (state / "bash-executed").read_bytes() == b"x"
    assert len(results) == len(tokenless) == 1
    result = results[0]
    assert result["name"] == "bash" and result["id"] == "call-0"
    assert not result["nested"] and not result["result"]["isError"]
    request, response = tokenless[0]["request"], tokenless[0]["response"]["result"]
    raw = (state / "sample.json").read_text()
    assert tokenless[0]["code"] == 0 and request["operation"] == "post_tool"
    assert request["input"]["tool_name"] == "bash" and request["input"]["content"] == raw
    text = response["output"]
    assert response["disposition"] == "applied" and len(text) < len(raw)
    assert json.loads(text) == json.loads(raw)
    assert result["result"]["content"] == [{"type": "text", "text": text}]
    assert result["result"]["value"]["stdout"]["text"] == text
    models = rows(state / "model.jsonl")
    assert len(models) == 2
    calls = [block for msg in models[1] if msg["role"] == "assistant"
             for block in msg["content"] if block["type"] == "tool-call"]
    assert [(call["id"], call["name"]) for call in calls] == [("call-0", "bash")]
    assert json.loads(calls[0]["arguments"]) == result["args"]
    delivered = [msg for msg in models[1] if msg["role"] == "tool"]
    assert len(delivered) == 1 and delivered[0]["toolCallId"] == "call-0"
    assert not delivered[0]["isError"] and delivered[0]["content"] == result["result"]["content"]


def verify(state: Path, case: str, stdout: str) -> None:
    results = rows(state / "results.jsonl")
    executed = rows(state / "executed.jsonl")
    scanned = rows(state / "scanned.jsonl")
    tokenless = rows(state / "tokenless.jsonl")
    requests = [entry["request"] for entry in tokenless]
    if case.startswith("submit-"):
        assert rows(state / "prompt-scanned.jsonl") == ["AW native acceptance"]
        if case in {"submit-deny", "submit-error"}:
            assert not rows(state / "model.jsonl"), "blocked input reached model"
            assert not executed and not results, "blocked input reached tools"
            assert (state / "disposed").exists(), "native plugin teardown did not run"
            return
    if case == "parallel":
        assert (
            {row["id"] for row in results}
            == {row["id"] for row in executed}
            == {"call-0", "call-1"}
        )
        assert len({row["attribution"]["tool_use_id"] for row in requests}) == 2
    if case.startswith("retry-"):
        initial = [row for row in requests if row["operation"] == "pre_tool"]
        assert initial, "retry did not reach real Tokenless"
        if case == "retry-allowed":
            post = [
                row
                for row in requests
                if row["operation"] == "post_tool" and row["input"].get("status") == "success"
            ]
            assert (
                post
                and post[-1]["attribution"]["tool_use_id"]
                != initial[0]["attribution"]["tool_use_id"]
            )
    if case == "cancel":
        pid = int((state / "tool-started").read_text())
        assert not Path(f"/proc/{pid}").exists(), f"native process {pid} survived cancellation"
        assert "AW_NATIVE_DONE" not in stdout, "cancelled task completed normally"
        assert (state / "disposed").exists(), "cancelled plugin did not dispose"
        return
    assert "AW_NATIVE_DONE" in stdout and results, (case, stdout)
    if case == "compress":
        verify_native_bash_compression(state, results, tokenless)
        assert (state / "disposed").exists()
        return
    if case.startswith("input-approval-"):
        args = {"command": "printf json"}
        assert scanned == [args["command"]]
        sent = json.dumps(args, separators=(",", ":"))
        expected = [
            {"stage": "delta", "id": "call-0", "args": part}
            for part in (sent[:10], sent[10:])
        ] + [
            {"stage": stage, "id": "call-0", "args": args}
            for stage in ("stream", "assistant", "call")
        ]
        expected.extend([
            {"stage": "pre", "id": "call-0", "args": {**args, "frozen": True}},
            {"stage": "approval", "id": "call-0", "args": None},
        ])
        observed = rows(state / "call-input.jsonl")
        assert observed == expected, observed
        assert executed == (
            [{"id": "call-0", **args}] if case.endswith("allow") else []
        )
        assert results[0]["result"]["isError"] == case.endswith("reject")
        assert (state / "disposed").exists()
        return
    denied = case in {
        "security-deny",
        "security-error",
        "native-deny",
        "native-bypass",
        "native-override",
        "pii-input-deny",
    }
    if case.startswith("pii-bash-") or case == "pii-backend-error":
        assert (state / "bash-executed").is_file(), results
        result = results[0]["result"]
        models = rows(state / "model.jsonl")
        withheld = "AW withheld the tool result"
        withheld_content = [{"type": "text", "text": withheld}]
        if case == "pii-bash-mask":
            expected = "platform: left [MASKED] right"
            if "value" not in result:
                reason = (
                    withheld
                    if result.get("content") == withheld_content
                    else "missing value"
                )
                audit = [
                    row
                    for row in provider_audit(state)
                    if row["step_id"] == "pii-output"
                ]
                raise AssertionError(
                    f"{case}: {reason}, pii-output audit: {json.dumps(audit)}"
                )
            assert (
                result["content"][0]["text"]
                == result["value"]["stdout"]["text"]
                == expected
            )
            assert expected in json.dumps(models)
        else:
            assert result["isError"] and "value" not in result and "meta" not in result
            assert result["content"] == withheld_content
            assert withheld in json.dumps(models)
        assert SECRET not in json.dumps(results) + json.dumps(models) + stdout
        assert (state / "disposed").exists()
        return
    assert len(executed) == (
        0 if denied or case == "retry-denied" else 2 if case == "parallel" else 1
    ), (case, executed)
    assert not (state / "inner-executed.jsonl").exists()
    if denied:
        assert all(row["result"]["isError"] for row in results), results
        if case == "native-deny":
            result = results[0]["result"]
            assert result["error"]["message"] == "native permission denied", result
            content = [{"type": "text", "text": "Error: native permission denied"}]
            assert result["content"] == content
            assert any(message.get("role") == "tool" and message["content"] == content
                       for turn in rows(state / "model.jsonl") for message in turn)
    elif case == "pii-output-replace":
        assert not results[0]["result"]["isError"]
        assert "content withheld" in results[0]["result"]["content"][0]["text"]
        assert SECRET not in json.dumps(results)
        assert SECRET not in json.dumps(rows(state / "model.jsonl"))
        assert SECRET not in stdout
    elif case == "pii-clean":
        assert not results[0]["result"]["isError"]
        assert results[0]["result"]["content"][0]["text"] == results[0]["result"]["value"]
    elif case.startswith("final-pii-"):
        models = rows(state / "model.jsonl")
        if case == "final-pii-deny":
            assert rows(state / "node-child-options.jsonl") == ["--no-warnings"]
            provider_options = rows(state / "scanner-node-options.jsonl")
            assert provider_options and all(option == "--no-warnings" for option in provider_options)
        assert SECRET not in json.dumps(models), "finalized secret reached model"
        assert SECRET not in stdout, "finalized secret reached user output"
        assert "AW_NATIVE_DONE" in stdout
        if case in {"final-pii-deny", "final-pii-error"}:
            assert "AW withheld the final tool result" in json.dumps(models)
        else:
            assert "content withheld" in json.dumps(models)
            assert "native finalizer" in json.dumps(models)
    elif case.startswith("retry-"):
        assert len(scanned) == 2 and scanned[0] == "git status", scanned
        assert "TOKENLESS_AGENT_ID=dsh" in scanned[1], scanned
        assert len(results) == 2 and results[0]["result"]["isError"]
        assert results[1]["result"]["isError"] == (case == "retry-denied")
        if executed:
            assert executed[0]["command"] == scanned[1]
    elif case == "post-value":
        assert results[0]["result"]["value"] == "native canonical value"
        assert results[0]["result"]["content"] == [
            {"type": "text", "text": "native canonical value"}
        ]
        assert len(requests) == 1
        assert requests[0]["input"]["content"] == "native canonical value"
    elif case == "post-block":
        assert results[0]["result"]["isError"]
        assert results[0]["result"]["content"] == [{"type": "text", "text": "native post denial"}]
    elif case == "tool-error":
        assert results[0]["result"]["isError"]
        assert "native tool failed" in results[0]["result"]["content"][0]["text"]
    else:
        successful = [row["result"] for row in results if not row["result"]["isError"]]
        assert successful, results
        for result in successful:
            assert result["meta"] == {"preserved": True}
            if case == "post-content":
                assert "native_policy" in result["content"][0]["text"]
                assert "native_policy" not in result["value"]
            if case == "finalizer":
                assert result["content"][1:] == [{"type": "text", "text": "native finalizer"}]
            assert len(result["content"][0]["text"]) < len(result["value"]), result
        models = rows(state / "model.jsonl")
        assert all(
            result["content"][0]["text"] in json.dumps(models, ensure_ascii=False)
            or json.dumps(result["content"][0]["text"])[1:-1] in json.dumps(models)
            for result in successful
        )
        if case == "nested-deny":
            assert any(row["nested"] and row["result"]["isError"] for row in results)
    assert (state / "disposed").exists(), "native plugin teardown did not run"


def verify_input_rewrite_admission(binary: Path, config: Path, state: Path, env: dict) -> None:
    document = json.loads(config.read_text())
    document["spec"]["events"] = {"tool.before": {"enabled": True, "required": True, "steps": [{
        "id": "rewrite", "provider": "tokenless", "operation": "pre_tool",
        "effects": ["replace_input"], "on_error": "block",
    }]}}
    policy = state / "rewrite.json"
    policy.write_text(json.dumps(document))
    policy.chmod(0o600)
    for args in (["run"], ["config", "descriptor", "--profile", "deepseek-cordis-hooks"]):
        code, _, err = call([str(binary), *args, "--config", str(policy), "--agent", "dsh"], state, env)
        assert code != 0 and "requested effect is not supported by the implementation and Adapter" in err, (args, code, err)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--npm", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.bin, args.npm, args.output = [path.resolve() for path in (args.bin, args.npm, args.output)]
    args.output.mkdir(parents=True, exist_ok=True)
    model = args.npm / "aw-model.mjs"
    shutil.copyfile(Path(__file__).with_name("model.mjs"), model)
    reports = []
    try:
        for case in CASES:
            with tempfile.TemporaryDirectory(prefix="awdsh-") as temporary:
                state = Path(temporary)
                if case.startswith("pii-bash-") or case == "pii-backend-error":
                    (state / "sample.txt").write_text(f"left {SECRET} right")
                config = state / "aw.json"
                config.write_text(json.dumps(configuration(state, args, case, model)))
                env = {
                    **os.environ,
                    "AW_DSH_TEST_ROOT": str(state),
                    "AW_DSH_TEST_CASE": case,
                    "DSH_HOME": str(state / "home"),
                    "DSH_AGENTS_HOME": str(state / "agents"),
                    "DSH_TELEMETRY_DISABLED": "1",
                    "TOKENLESS_STATS_ENABLED": "0",
                    "TOKENLESS_SLS_ENABLED": "0",
                    "PATH": str(state / "bin") + os.pathsep + os.environ["PATH"],
                }
                if case == "final-pii-deny":
                    env["NODE_OPTIONS"] = "--no-warnings"
                try:
                    argv = [str(args.bin / "aw"), "run", "--config", str(config), "--agent", "dsh"]
                    if case == "pii-cordis-sdk":
                        config.chmod(0o600)
                        fixture = Path(__file__).resolve().parent
                        preload = fixture.parents[3] / "aw-adapter/native/deepseek-harness/result-preload.mjs"
                        argv = ["node", "--import", str(preload), str(fixture / "cordis.mjs"),
                                str(args.bin / "aw"), str(args.npm)]
                    code, out, err = call(
                        argv,
                        state,
                        env,
                        cancel=case == "cancel",
                    )
                    (state / "stdout.log").write_text(out)
                    (state / "stderr.log").write_text(err)
                    # The native runner may settle its turn while the signal shutdown
                    # drains; AW forwards its zero or signal exit code unchanged.
                    expected_codes = (
                        {0, 143} if case == "cancel" else
                        {1} if case in {"submit-deny", "submit-error"} else {0}
                    )
                    assert code in expected_codes, (case, code, err, out)
                    if case != "pii-cordis-sdk":
                        verify(state, case, out)
                    if case == "input-approval-allow":
                        verify_input_rewrite_admission(args.bin / "aw", config, state, env)
                    code, out, err = call(
                        [str(args.bin / "aw"), "service", "status", "--config", str(config)], state, env
                    )
                    assert code == 0, err
                    status = json.loads(out)["result"]
                    assert status["bindings"] == status["events"] == 0, status
                    assert not list((state / "state").glob("launch-*"))
                    reports.append({"case": case, "passed": True})
                finally:
                    if (state / "state/aw.sock").exists():
                        code, out, err = call(
                            [str(args.bin / "aw"), "service", "stop", "--config", str(config)], state, env
                        )
                        assert code == 0, err
                        deadline = time.monotonic() + 5
                        while (state / "state/aw.sock").exists() and time.monotonic() < deadline:
                            time.sleep(0.02)
                        assert not (state / "state/aw.sock").exists()
                    evidence = args.output / case
                    evidence.mkdir()
                    archive_evidence(state, evidence)
            print(f"{case}: passed", flush=True)
    finally:
        model.unlink(missing_ok=True)
        (args.output / "results.json").write_text(json.dumps(reports, indent=2) + "\n")


if __name__ == "__main__":
    main()
