"""Short-policy deployment and final-history assertions for Hermes 0.23.1."""

import json
from pathlib import Path
import shlex
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import short_policy
from short_policy import SCENARIOS


EXECUTED = {"shell_allowed", "compression_adopted", "compression_recoverable_failure"}


def request_case(request: dict) -> str | None:
    prompt = json.dumps(
        [message for message in request.get("messages", []) if message.get("role") == "user"]
    )
    return next((case for case in SCENARIOS if case in prompt), None)


def output(case: str) -> str:
    return json.dumps(
        {
            "case": case,
            "marker": "AW_COMPRESSION_FAILURE" if case == "compression_recoverable_failure" else "public",
            "values": list(range(100)),
        },
        indent=2,
    )


def command(case: str, work: Path) -> str:
    marker = work / f"{case}.marker"
    if case in {"shell_denied", "shell_required_failure"}:
        return f"printf denied > {shlex.quote(str(marker))}"
    if case == "shell_changed_after_check":
        return f"printf original > {shlex.quote(str(marker))}"
    executed = work / f"{case}.executed"
    return (
        f"printf x >> {shlex.quote(str(executed))} && "
        f"printf %s {shlex.quote(output(case))}"
    )


def bind(
    config: dict,
    root: Path,
    tokenless: Path,
    tokenless_provider: Path,
    sec_core_provider: Path,
) -> Path:
    scanner = root / "short-scanner.py"
    scanner.write_text(
        f"#!{sys.executable}\n" + Path(__file__).with_name("short_scanner.py").read_text()
    )
    scanner.chmod(0o700)
    wrapper = short_policy.record_tokenless(root, tokenless)
    config["spec"]["providers"].update(
        {
            "security": {
                "protocol": "aw-provider/v1alpha2",
                "transport": {
                    "type": "stdio",
                    "location": "agent",
                    "argv": [
                        str(sec_core_provider.resolve()),
                        "--cli",
                        str(scanner),
                        "--socket",
                        str(root / "scanner.sock"),
                    ],
                },
                "timeout_ms": 2000,
                "max_output_bytes": 65536,
                "config": {"version": 1, "mode": "block"},
            },
            "tokenless": {
                "protocol": "aw-provider/v1alpha2",
                "transport": {
                    "type": "stdio",
                    "location": "agent",
                    "argv": [
                        str(tokenless_provider.resolve()),
                        "--cli",
                        str(wrapper),
                        "--data-dir",
                        str(root / "tokenless"),
                    ],
                },
                "timeout_ms": 4000,
                "max_output_bytes": 1048576,
                "config": {"version": 1},
            },
        }
    )
    return short_policy.write(
        config,
        root,
        {
            "shell_scan": {"provider": "security", "version": "0.2.4"},
            "tool_output_compression": {"provider": "tokenless", "version": "0.2.4"},
        },
    )


def verify(
    aw: Path,
    config: Path,
    root: Path,
    work: Path,
    requests: list,
    status: dict,
    policy_blocks: int,
    required_failures: int,
) -> dict:
    assert status["result"]["bindings"] == 0 and status["result"]["events"] == 0, status
    scans = [
        json.loads(line)
        for line in (root / "short-scans.jsonl").read_text().splitlines()
    ]
    assert [row["case"] for row in scans] == list(SCENARIOS), scans
    observations = []
    optional_faults = []
    for journal in (root / "state").rglob("*.jsonl"):
        for line in journal.read_text().splitlines():
            record = json.loads(line)["record"]
            if record.get("call", {}).get("step_id") == "tokenless.tool_output_compression.compress-output" and record.get("status") == "error":
                optional_faults.append((record.get("failure"), record.get("failure_action"), record.get("assurance")))
            if record.get("call", {}).get("step_id") == "shell-observe":
                observations.append(record["status"])
    assert not observations, observations
    assert optional_faults == [("provider", "report", "best_effort")], optional_faults
    for case in SCENARIOS:
        marker = work / f"{case}.marker"
        executed = work / f"{case}.executed"
        if case in EXECUTED:
            assert not marker.exists() and executed.read_text() == "x", case
        else:
            assert not marker.exists() and not executed.exists(), case

    wires = [
        json.loads(line)
        for line in (root / "tokenless-wire.jsonl").read_text().splitlines()
    ]
    assert len(wires) == len(EXECUTED) and [row["code"] for row in wires] == [0, 0, 7], wires
    delivered = {}
    envelopes = {}
    failure_delivery = None
    for case in EXECUTED:
        rows = [row for row in requests if row["case"] == case and row["results"]]
        assert len(rows) == 1 and len(rows[0]["results"]) == 1, (case, rows)
        content = rows[0]["results"][0]
        assert isinstance(content, str), (case, content)
        wire = next(row for row in wires if output(case) == row["request"]["input"]["content"])
        assert wire["request"]["operation"] == "post_tool", wire
        envelope = json.loads(content)
        delivered[case] = envelope["output"]
        envelopes[case] = {key: value for key, value in envelope.items() if key != "output"}
        if case == "compression_recoverable_failure":
            assert delivered[case] == output(case), envelope
            failure_delivery = "original"
        else:
            assert len(delivered[case]) < len(output(case)), envelope
            assert json.loads(delivered[case]) == json.loads(output(case)), envelope
            assert delivered[case] == wire["response"]["result"]["output"], envelope
    assert len(set(json.dumps(value, sort_keys=True) for value in envelopes.values())) == 1, envelopes

    changed = [row for row in requests if row["case"] == "shell_changed_after_check" and row["results"]]
    assert len(changed) == 1 and "checked tool input changed" in changed[0]["results"][0], changed
    assert policy_blocks == 1 and required_failures == 1, (policy_blocks, required_failures)
    checked = json.loads(
        subprocess.check_output(
            [str(aw), "config", "validate", "--config", str(config), "--json"],
            timeout=5,
        )
    )["result"]
    assert checked["policy_source_sha256"] == short_policy.digest(), checked
    return {
        "status": "passed",
        "policy_sha256": short_policy.digest(),
        "cases": [{"case": case, "passed": True} for case in SCENARIOS],
        "pre_events": len(scans),
        "observed_completions": len(observations),
        "after_events": len(wires),
        "denied_policy_blocks": policy_blocks,
        "required_failures": required_failures,
        "tokenless_calls": len(wires),
        "failure_delivery": failure_delivery,
        "instance_released": True,
        "gateway_stopped": True,
    }
