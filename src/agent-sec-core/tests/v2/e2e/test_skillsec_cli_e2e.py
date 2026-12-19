"""Exercise the installed Rust core without importing the Python Ledger implementation."""

import json
import os
import socket
from pathlib import Path
from typing import Any


def test_installed_skillsec_lifecycle_and_safe_audit(
    daemon: Any, tmp_path: Path
) -> None:
    skill = tmp_path / "fixture"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: fixture\ndescription: Installed SkillSec fixture\n---\nSafe content\n"
    )
    script = skill / "run.sh"
    script.write_text("echo initial\n")
    path = str(skill)
    config = daemon.socket_path.with_suffix(".skillsec.json")
    config_before = config.read_bytes()

    def run(*args: str) -> dict[str, Any]:
        return daemon.request("skill-ledger", *args)

    assert run("status")["keys"]["initialized"] is False
    assert run("analyze", path)["coverage_complete"] is True
    assert not (skill / ".skill-meta").exists()
    assert run("status")["keys"]["initialized"] is False
    run("init", "--no-baseline")
    assert not (skill / ".skill-meta").exists()
    scanners = {item["name"] for item in run("list-scanners")["scanners"]}
    assert {"code-scanner", "static-scanner"} <= scanners

    scanned = run("scan", path)
    assert scanned["versionId"] == "v000001"
    assert scanned["activation"]["activationPending"] is False
    assert run("check", path)["status"] == "pass"
    assert run("scan", path)["status"] == "noop"
    assert run("scan", path, "--force")["versionId"] == "v000001"
    script.write_text("echo changed\n")
    assert run("check", path)["status"] == "drifted"
    assert run("scan", path)["versionId"] == "v000002"

    findings = tmp_path / "findings.json"
    findings.write_text(
        json.dumps(
            [{"rule": "synthetic-risk", "level": "deny", "message": "PRIVATE_FINDING"}]
        )
    )
    run("certify", path, "--findings", str(findings), "--delete-findings")
    assert not findings.exists()
    denied = daemon.cli("skill-ledger", "check", path)
    assert denied.returncode == 1
    assert json.loads(denied.stdout)["status"] == "deny"

    run("decide", path, "--action", "allow", "--reason", "PRIVATE_REASON")
    assert run("show", path)["exposureState"] == "active"
    run("decide", path, "--action", "always_allow")
    run("decide", path, "--action", "block")
    assert run("show", path)["exposureState"] == "hidden"
    run("decide", path, "--clear")
    run("decide", path, "--action", "rollback", "--version", "v000001")
    assert script.read_text() == "echo initial\n"
    output = tmp_path / "export"
    run("export", path, "--version", "v000001", "--output", str(output))
    assert (output / "snapshot" / "run.sh").read_text() == "echo initial\n"
    assert run("audit", path, "--verify-snapshots")["valid"] is True
    run("activate", path)

    old_fingerprint = run("status")["keys"]["fingerprint"]
    key = daemon.socket_path.with_suffix(".state") / "signing-key.pk8"
    key_before = key.read_bytes()
    manifest = skill / ".skill-meta/latest.json"
    manifest_before = manifest.read_bytes()
    for arguments in (("rotate-keys",), ("init", "--force-keys")):
        rejected = daemon.cli("skill-ledger", *arguments)
        assert rejected.returncode != 0
        assert "not supported" in rejected.stderr
    for params in (
        {"command": "rotate-keys"},
        {"command": "init", "forceKeys": True, "baseline": False},
        {"command": "init", "forceKeys": True, "skillDirs": [path]},
    ):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(daemon.socket_path))
            client.sendall(
                json.dumps({"method": "action.skill_sec", "params": params}).encode()
                + b"\n"
            )
            with client.makefile("rb") as response:
                rejected = json.loads(response.readline())["result"]
        assert rejected["success"] is False
        assert rejected["exitCode"] == 1
        assert rejected["errorType"] == "NotImplementedError"
        assert "not supported" in rejected["error"]
    assert run("status")["keys"]["fingerprint"] == old_fingerprint
    assert key.read_bytes() == key_before
    assert manifest.read_bytes() == manifest_before
    assert config.read_bytes() == config_before
    assert config.stat().st_uid == 0
    assert config.stat().st_mode & 0o777 == 0o600
    assert run("check", path)["status"] == "pass"
    assert run("status", "--verbose")["skills"]["discovered"] == 1

    audit_path = daemon.socket_path.with_suffix(".audit") / "security-events.jsonl"
    events = [json.loads(line) for line in audit_path.read_text().splitlines()]
    assert events
    for event in events:
        assert event["event_type"] == "skill_ledger"
        assert event["uid"] == 0
        details = json.dumps(event["details"])
        for private_value in (
            "PRIVATE_FINDING",
            "PRIVATE_REASON",
            "echo initial",
            path,
        ):
            assert private_value not in details


def test_skillsec_and_both_scanners_share_the_configured_daemon(
    pii_environment: tuple[Path, Path], start_daemon: Any, tmp_path: Path
) -> None:
    rules = tmp_path / "rules.yaml"
    rules.write_text(
        '- type: internal_reference\n  regex: "REF-[0-9]{4}"\n  severity: deny\n'
    )
    daemon = start_daemon(admin_uids=[], pii_rules=rules)
    pii = daemon.request("scan-pii", "--text", "REF-1234")
    assert pii["verdict"] == "deny"
    assert pii["summary"]["custom_rules"]["status"] == "loaded"
    assert [finding["type"] for finding in pii["findings"]] == ["internal_reference"]
    code = daemon.request("scan-code", "--code", "rm -rf /tmp/skillsec-fixture")
    assert code["ok"] and code["verdict"] == "warn"

    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: fixture\ndescription: Combined runtime fixture\n---\nSafe content\n"
    )
    assert daemon.request("skill-ledger", "analyze", str(skill))["coverage_complete"]
    assert not daemon.request("skill-ledger", "status")["keys"]["initialized"]
    assert not (skill / ".skill-meta").exists()

    events = [
        json.loads(line)
        for line in (pii_environment[0] / "security-events.jsonl")
        .read_text()
        .splitlines()
    ]
    assert [event["event_type"] for event in events] == [
        "pii_scan",
        "code_scan",
        "skill_ledger",
        "skill_ledger",
    ]
    assert all(event["uid"] == os.getuid() for event in events)
    assert len({event["event_id"] for event in events}) == 4
    assert "REF-1234" not in json.dumps(events)


def test_skillsec_rejects_unregistered_scanners_before_keys_and_certify(
    daemon: Any, tmp_path: Path
) -> None:
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Unregistered scanner test\n---\nSafe content\n"
    )
    findings = tmp_path / "findings.json"
    findings.write_text("[]")
    path = str(skill)
    key_path = daemon.socket_path.with_suffix(".state") / "signing-key.pk8"

    # Before key creation: unregistered scanners fail non-zero with no key or ledger writes.
    for args in (
        ("scan", path, "--scanners", "code-scanner,no-such-scanner"),
        ("scan", path, "--force", "--scanners", "no-such-scanner"),
        ("certify", path, "--findings", str(findings), "--scanner", "no-such-scanner"),
    ):
        rejected = daemon.cli("skillsec", *args)
        assert rejected.returncode != 0, (args, rejected.stdout, rejected.stderr)
        assert "no-such-scanner" in rejected.stderr
        assert not key_path.exists()
        assert not (skill / ".skill-meta").exists()

    # Initialize ledger via default scan.
    scanned = daemon.request("skillsec", "scan", path)
    assert scanned["versionId"] == "v000001"
    latest_path = skill / ".skill-meta/latest.json"
    latest_before = latest_path.read_bytes()

    # After initialization: mixed, forced, and certify unregistered names fail without mutation.
    for args in (
        ("scan", path, "--scanners", "code-scanner,no-such-scanner"),
        ("scan", path, "--force", "--scanners", "no-such-scanner"),
        ("certify", path, "--findings", str(findings), "--scanner", "no-such-scanner"),
    ):
        rejected = daemon.cli("skillsec", *args)
        assert rejected.returncode != 0, (args, rejected.stdout, rejected.stderr)
        assert "no-such-scanner" in rejected.stderr
        assert latest_path.read_bytes() == latest_before

    # Control: registered scanner succeeds on certify and records authentic provenance.
    certified = daemon.request(
        "skillsec",
        "certify",
        path,
        "--findings",
        str(findings),
        "--scanner",
        "skill-vetter",
    )
    assert certified["status"] == "scanned"
    assert certified["scannersRun"] == ["skill-vetter"]
