"""Real CLI/daemon assignment lifecycle over UDS, without a matching target.

See test_policy_delivery_e2e.py for real discovery and HTTP delivery to a mock.
"""

import json
from pathlib import Path

from tests.v2.automatic import file_rule, wait_scope, wait_withdrawn, withdraw


def test_help_and_version_do_not_require_a_daemon(cli):
    # --help / --version resolve entirely in the parser; no socket, no daemon.
    for flag in ("--help", "--version"):
        result = cli(flag)
        assert result.returncode == 0, result.stderr
        assert result.stdout != ""


def _write_template(tmp_path: Path, name: str, files: list[str]) -> str:
    """Writes a targeted file-read policy and returns its path."""
    path = tmp_path / name
    path.write_text("".join(file_rule(filename) for filename in files))
    return str(path)


def test_policy_assignment_snapshot_and_cleanup(daemon, tmp_path):
    source = _write_template(tmp_path, "policy.cedar", ["/workspace/important"])
    policy = daemon.request("policy", "create", "--name", "initial", "--file", source)
    scope = wait_scope(daemon.request, policy, process_name="cosh")
    shell = wait_scope(daemon.request, policy, process_name="cosh-shell")
    scope_id = scope["scopeId"]
    assert "revision" not in scope
    assert scope["policySnapshots"][0]["template"] == policy["template"]
    source = _write_template(tmp_path, "policy.cedar", ["/srv/data"])
    updated = daemon.request(
        "policy",
        "update",
        "--policy-id",
        policy["policyId"],
        "--name",
        "updated",
        "--file",
        source,
    )
    assert updated["revision"] == 2
    current = wait_scope(daemon.request, updated, process_name="cosh")
    updated_shell = wait_scope(daemon.request, updated, process_name="cosh-shell")
    assert updated_shell["scopeId"] == shell["scopeId"]
    assert (
        current["scopeId"] == scope_id
        and current["policySnapshots"][0]["template"] == updated["template"]
    )
    assert daemon.request("scope", "get", "--scope-id", scope_id) == current
    stale = daemon.cli(
        "policy", "get", "--policy-id", policy["policyId"], "--revision", "1"
    )
    assert (
        stale.returncode == 1
        and json.loads(stale.stderr)["error"]["code"] == "not_found"
    )
    for resource, count in (("policy", 1), ("scope", 2), ("binding", 0)):
        page = daemon.request(resource, "list", "--limit", "10", "--offset", "0")
        assert page["total"] == len(page["items"]) == count
    missing = daemon.cli("binding", "get", "--binding-id", "missing")
    assert (
        missing.returncode == 1
        and json.loads(missing.stderr)["error"]["code"] == "not_found"
    )
    withdraw(daemon.request, updated)
    wait_withdrawn(daemon.request, scope_id)
    wait_withdrawn(daemon.request, shell["scopeId"])
    for resource, operations in (
        ("scope", ("create", "update", "delete", "retry")),
        ("binding", ("create", "update", "delete")),
    ):
        for operation in operations:
            assert daemon.cli(resource, operation).returncode == 2


def test_raw_cedar_files_round_trip_through_the_daemon(cli, daemon, tmp_path):
    # `policy default` output is the canonical raw Cedar file a user edits and imports.
    exported = cli("policy", "default")
    assert exported.returncode == 0, exported.stderr
    baseline = tmp_path / "baseline.cedar"
    baseline.write_text(exported.stdout)
    schema = {"schemaId": "seccore.system", "revision": 3}
    policy = daemon.request(
        "policy", "create", "--name", "baseline", "--file", str(baseline)
    )
    assert policy["template"] == {
        "language": "cedar",
        "content": {"schema": schema, "text": exported.stdout},
    }

    protect = tmp_path / "protect.cedar"
    protect.write_text(
        'forbid(principal, action == SecCore::Action::"file.write", resource)\n'
        'when { context.input.operation == SecCore::WriteOperation::"delete"\n'
        '  && resource.path == "/workspace/important" };\n'
    )
    updated = daemon.request(
        "policy",
        "update",
        "--policy-id",
        policy["policyId"],
        "--name",
        "protect",
        "--language",
        "cedar",
        "--schema-id",
        "seccore.system",
        "--schema-revision",
        "3",
        "--file",
        str(protect),
    )
    assert updated["revision"] == 2
    assert updated["template"]["content"] == {
        "schema": schema,
        "text": protect.read_text(),
    }

    envelope = tmp_path / "protect.json"
    envelope.write_text(json.dumps(updated["template"]))
    assert (
        daemon.request(
            "policy",
            "update",
            "--policy-id",
            policy["policyId"],
            "--name",
            "protect",
            "--language",
            "json",
            "--file",
            str(envelope),
        )
        == updated
    )

    native = tmp_path / "native.json"
    native.write_text(
        json.dumps(
            {
                "specVersion": "0.1",
                "rules": [
                    {
                        "effect": "block",
                        "category": "file",
                        "action": "write",
                        "target": {"type": "file", "path": "/workspace/important"},
                        "where": {"operation": {"eq": "delete"}},
                    }
                ],
            }
        )
    )
    for source in (str(native), str(envelope)):
        for operation in ("create", "update"):
            args = ["policy", operation, "--name", "legacy", "--file", source]
            if operation == "update":
                args.extend(["--policy-id", policy["policyId"]])
            rejected = daemon.cli(*args)
            assert rejected.returncode == 1, rejected.stderr
            assert rejected.stdout == ""
            assert json.loads(rejected.stderr)["error"]["code"] == "invalid_argument"
            assert daemon.request("policy", "list")["items"] == [updated]

    source = json.loads(envelope.read_text())
    for revision in ("1", "2", "4", "99"):
        source["content"]["schema"]["revision"] = int(revision)
        envelope.write_text(json.dumps(source))
        for rejected in (
            cli(
                "--socket",
                str(tmp_path / "absent.sock"),
                "policy",
                "create",
                "--name",
                "unsupported",
                "--schema-revision",
                revision,
                "--file",
                str(protect),
            ),
            daemon.cli(
                "policy",
                "update",
                "--policy-id",
                policy["policyId"],
                "--name",
                "unsupported",
                "--language",
                "json",
                "--file",
                str(envelope),
            ),
        ):
            assert rejected.returncode == 1
            assert rejected.stdout == ""
            response = json.loads(rejected.stderr)
            assert response["requestId"].startswith("cli-")
            assert response["error"]["code"] == "invalid_argument"
            message = response["error"]["message"]
            assert (
                f"unsupported Cedar schema seccore.system revision {revision}"
                in message
            )
            assert "use seccore.system revision 3" in message
        assert daemon.request("policy", "list")["items"] == [updated]
