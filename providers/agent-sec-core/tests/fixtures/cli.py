#!/usr/bin/python3
"""Public CLI fixture: record literal argv, then emit a configured result."""

import json
import os
from pathlib import Path
import re
import sys
import time

root = Path(__file__).resolve().parent
stat = Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")", 1)[1].split()
(root / "cli.pid").write_text(f"{os.getpid()} {stat[19]}")
(root / "argv.json").write_text(json.dumps(sys.argv[1:]))
stdin = sys.stdin.buffer.read()
(root / "stdin.bin").write_bytes(stdin)
case = json.loads((root / "case.json").read_text())
if "scan-code" in sys.argv and "scan_barrier" in case:
    ready, peer = map(Path, case["scan_barrier"])
    ready.touch()
    deadline = time.monotonic() + 3
    while not peer.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("peer scan did not arrive")
        time.sleep(0.01)
if case.get("record_health_environment"):
    (root / "environment.json").write_text(json.dumps({
        key: os.environ.get(key) for key in ["AGENT_SEC_DAEMON_SOCKET",
        "AGENT_SEC_HEALTH_TIMEOUT_SECONDS", "AGENT_SEC_TEST_SKIP_SERVER_UID_CHECK"]
    }))
if "scan-pii" in sys.argv:
    text = stdin.decode()
    (root / "stdin.txt").write_text(text)
    with (root / "scans.jsonl").open("a") as scans:
        scans.write(json.dumps({"text": text, "argv": sys.argv[1:]}) + "\n")
    source = sys.argv[sys.argv.index("--source") + 1]
    if case.get("pii"):
        pattern = case.get("pii_pattern", "SENSITIVE")
        risk = re.search(pattern, text) is not None
        warning = case.get("pii_warning")
        warning_pattern = case.get("pii_warning_pattern") or (
            re.escape(warning) if warning else None
        )
        verdict = (
            "warn"
            if warning_pattern and re.search(warning_pattern, text) is not None
            else "pass"
        )
        case["stdout"] = {"ok": True, "verdict": "deny" if risk else verdict,
                          "summary": {"source": source, "truncated": False,
                                      "bytes_scanned": len(text.encode())}}
        summary = case["stdout"]["summary"]
        if "v1_ruleset_sha256" in case:
            ruleset_hash = case["v1_ruleset_sha256"]
            if "--redact-output" in sys.argv:
                ruleset_hash = case.get("v1_redaction_sha256", ruleset_hash)
            summary["custom_rules"] = {
                "status": "loaded", "runtime_error_count": 0, "budget_exhausted": False,
                "truncated": False, "ruleset_sha256": ruleset_hash,
            }
        else:
            summary["ruleset_id"] = case.get("ruleset_id", "fixture-v2")
        if "--redact-output" in sys.argv:
            replacement = case.get("pii_replacement", "[MASKED]")
            warn_replacement = case.get("pii_warning_replacement", "[MASKED]")
            spans = [
                (m.start(), m.end(), 0, "fixture", m.expand(replacement))
                for m in re.finditer(pattern, text)
            ]
            if warning_pattern:
                spans.extend(
                    (m.start(), m.end(), 1, "warning_fixture", m.expand(warn_replacement))
                    for m in re.finditer(warning_pattern, text)
                )
            spans.sort(key=lambda item: (item[0], item[2], -item[1]))
            case["stdout"]["findings"] = [
                {"type": kind, "span": {"start": start, "end": end}}
                for start, end, _, kind, _ in spans
            ]
            summary["total"] = len(spans)
            out, cursor = [], 0
            for start, end, _, _, masked in spans:
                if start < cursor:
                    continue
                out.append(text[cursor:start])
                out.append(masked)
                cursor = end
            out.append(text[cursor:])
            case["stdout"]["redacted_text"] = "".join(out)
            case.update(case.get("redactions_by_text", {}).get(text, case.get("redaction", {})))
time.sleep(case.get("sleep", 0))
sys.stderr.write(case.get("stderr", "") + "e" * case.get("stderr_repeat", 0))
sys.stderr.flush()
sys.stdout.write(case.get("raw", json.dumps(case.get("stdout"))))
sys.stdout.write("o" * case.get("stdout_repeat", 0))
sys.stdout.flush()
sys.exit(case.get("exit", 0))
