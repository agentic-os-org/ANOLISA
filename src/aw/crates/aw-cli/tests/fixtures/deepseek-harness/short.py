"""Exercise the four-line policy through the pinned real DeepSeek headless runtime."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import native
import short_policy


CASES = [
    "shell_allowed",
    "shell_denied",
    "shell_required_failure",
    "shell_changed_after_check",
    "compression_adopted",
    "compression_recoverable_failure",
]


def verify(state: Path, case: str) -> dict:
    results = native.rows(state / "results.jsonl")
    scanned = native.rows(state / "scanned.jsonl")
    tokenless = native.rows(state / "tokenless.jsonl")
    models = native.rows(state / "model.jsonl")
    assert len(models) == 2, (case, models)
    assert (state / "disposed").exists(), case
    if case in {"shell_denied", "shell_required_failure"}:
        assert len(scanned) == 1 and len(results) == 1, (case, scanned, results)
        assert results[0]["result"]["isError"], results
        assert not (state / "denied.marker").exists(), case
        assert not tokenless, "denied Shell reached compression"
        return {"scans": len(scanned), "side_effect": False}

    if case == "shell_changed_after_check":
        original = "printf original > original.marker && cat sample.json"
        changed = "printf late > late.marker && cat sample.json"
        assert scanned in ([original], [original, changed]), scanned
        assert len(results) == 1 and results[0]["result"]["isError"], results
        assert not (state / "original.marker").exists()
        assert not (state / "late.marker").exists(), "mutated input executed after its AW check"
        assert not tokenless, "rejected mutation reached compression"
        return {"rechecked": len(scanned) == 2, "side_effect": False}

    assert (state / "shell-executed").read_bytes() == b"x", case
    assert len(results) == 1 and len(tokenless) == 1, (case, results, tokenless)
    result = results[0]
    assert result["name"] == "bash", result
    request = tokenless[0]["request"]
    assert request["operation"] == "post_tool", request
    raw = (state / "sample.json").read_text()
    assert request["input"]["content"] == raw, request
    delivered = [message for message in models[1] if message.get("role") == "tool"]
    assert len(delivered) == 1, delivered
    assert not result["result"]["isError"], result
    if case == "shell_allowed":
        return {"scans": len(scanned), "executions": 1}

    assert len(scanned) == 1, scanned
    text = result["result"]["content"][0]["text"]
    assert result["result"]["value"]["stdout"]["text"] == text, result
    assert delivered[0]["content"] == result["result"]["content"], delivered
    if case == "compression_adopted":
        response = tokenless[0]["response"]["result"]
        assert tokenless[0]["code"] == 0 and response["disposition"] == "applied"
        text = response["output"]
        assert len(text) < len(raw) and json.loads(text) == json.loads(raw)
        assert result["result"]["content"] == [{"type": "text", "text": text}]
        return {"compressed": True, "model_adopted": True, "executions": 1}

    assert tokenless[0]["code"] == 7 and "response" not in tokenless[0], tokenless
    assert text == raw, "recoverable compression failure did not retain the original"
    return {"compressor_exit_code": tokenless[0]["code"], "original_adopted": True, "executions": 1}


def run_case(args: argparse.Namespace, case: str, model: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="aw-dsh-short-") as temporary:
        state = Path(temporary)
        document = native.configuration(state, args, case, model)
        provider_argv = document["spec"]["providers"]["tokenless"]["transport"]["argv"]
        provider = state / "tokenless-provider.py"
        provider.write_text(f"""#!{sys.executable}
import json,pathlib,subprocess,sys
raw=sys.stdin.buffer.read()
result=subprocess.run({provider_argv!r},input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20)
with (pathlib.Path(__file__).parent/'tokenless-provider.jsonl').open('a') as output:
 output.write(json.dumps({{'request':json.loads(raw),'stdout':result.stdout.decode(),'stderr':result.stderr.decode(),'code':result.returncode}})+'\\n')
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
raise SystemExit(result.returncode)
""")
        provider.chmod(0o700)
        document["spec"]["providers"]["tokenless"]["transport"]["argv"] = [str(provider)]
        capabilities = {
            "shell_scan": {"provider": "security", "version": "0.2.4"},
            "tool_output_compression": {"provider": "tokenless", "version": "0.2.4"},
        }
        config = short_policy.write(document, state, capabilities)
        assert short_policy.digest() == "aef5bb405bf2bb261715c40dc183704ec0b1f4f0c5f63f601d4419be9a152ef8"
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
        evidence = args.output / case
        evidence.mkdir(parents=True)
        try:
            code, out, err = native.call(
                [str(args.bin / "aw"), "config", "validate", "--config", str(config), "--json"],
                state,
                env,
            )
            assert code == 0, err
            validated = json.loads(out)["result"]
            assert validated["policy_source_sha256"] == short_policy.digest(), validated
            (evidence / "validation.json").write_text(json.dumps(validated, indent=2) + "\n")
            code, out, err = native.call(
                [str(args.bin / "aw"), "run", "--config", str(config), "--agent", "dsh"],
                state,
                env,
            )
            (state / "stdout.log").write_text(out)
            (state / "stderr.log").write_text(err)
            assert code == 0, (case, code, out, err)
            details = verify(state, case)
            code, out, err = native.call(
                [str(args.bin / "aw"), "service", "status", "--config", str(config)], state, env
            )
            assert code == 0, err
            status = json.loads(out)["result"]
            assert status["bindings"] == status["events"] == 0, status
            return {"case": case, "passed": True, **details}
        finally:
            if (state / "state/aw.sock").exists():
                code, _, err = native.call(
                    [str(args.bin / "aw"), "service", "stop", "--config", str(config)], state, env
                )
                assert code == 0, err
                deadline = time.monotonic() + 5
                while (state / "state/aw.sock").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert not (state / "state/aw.sock").exists()
            for path in state.iterdir():
                if path.is_file():
                    shutil.copyfile(path, evidence / path.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--npm", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    args.bin, args.npm, args.output = [path.resolve() for path in (args.bin, args.npm, args.output)]
    args.output.mkdir(parents=True, exist_ok=True)
    model = args.npm / "aw-model.mjs"
    shutil.copyfile(Path(__file__).with_name("model.mjs"), model)
    reports = []
    try:
        for case in args.case or CASES:
            reports.append(run_case(args, case, model))
            print(f"DeepSeek short policy {case}: passed", flush=True)
    finally:
        model.unlink(missing_ok=True)
        (args.output / "results.json").write_text(json.dumps(reports, indent=2) + "\n")


if __name__ == "__main__":
    os.umask(0o077)
    main()
