"""Validate Qoder hooks and Scope submissions against real Btrfs snapshots."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def digest(value: object) -> str:
    wire = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(wire.encode()).hexdigest()


def run(
    *command: str | Path,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> str:
    result = subprocess.run(
        command, input=input_text, env=env, cwd=cwd, capture_output=True, text=True, timeout=25
    )
    if result.returncode:
        raise RuntimeError(
            f"{command!r} exited {result.returncode}\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout


def main(root: Path) -> None:
    aw = root / "bin/aw"
    ws_ckpt = root / "bin/ws-ckpt"
    traced_cli = root / "bin/traced-ws-ckpt"
    call_log = root / "launch/checkpoint-calls"
    workspace = root / "workspace"
    data = workspace / "data.txt"
    config = root / "launch/aw.yaml"
    state = root / "launch/aw-state"
    prefix = root / "home/prefix"
    provider = Path(os.environ["WS_CKPT_AW_PROVIDER"])
    bundle = root / "provider"
    installed_skill = root / "launch/.qoder/skills/ws-ckpt"
    skill = installed_skill / "scripts/auto-snapshot-aw.py"

    def submit(phase: str, *expected_statuses: str, cwd: Path | None = None) -> None:
        # The Hook receives the AW binding even when the Skill control variables are absent.
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("WS_CKPT_AW_")}
        run(aw, "run", "--config", config, "--agent", "qoder", "--", "--request-set-id", phase,
            env=environment, cwd=cwd)
        records = [
            json.loads(line)["record"]
            for path in (state / "journal").glob("*.jsonl")
            for line in path.read_text().splitlines()
        ]
        calls = [
            row
            for row in records
            if row.get("kind") == "provider" and row["call"]["step_id"] == "ws-ckpt-checkpoint"
        ]
        assert sorted(row["status"] for row in calls) == sorted(expected_statuses), calls

    def snapshots(path: Path = workspace) -> dict[str, dict]:
        response = json.loads(
            run(ws_ckpt, "list", "--workspace", path, "--format", "json", "--limit", "100")
        )
        return {row["id"]: row["meta"] for row in response["snapshots"]}

    def submission_reason(
        request_id: str, adapter: str, target: str, instance: str, session: str, turn: str,
        *, task: str | None = None, expected_status: str = "ok",
    ) -> str:
        # The metadata-only AW journal does not retain Provider effects.
        revision = hashlib.sha256(config.read_bytes()).hexdigest()
        submitted_input = {"text": "check this input"}
        startup = "fixture-startup"
        request = {
            "api_version": "aw-provider/v1alpha2",
            "request_id": request_id,
            "method": "invoke",
            "operation": "checkpoint",
            "config_revision": revision,
            "budget_ms": 4000,
            "allowed_effects": ["observe"],
            "config": {},
            "identity": {
                "configuration": {
                    "config_revision": revision,
                    "deployment_id": None,
                    "provenance": "platform_confirmed",
                },
                "instance": {
                    "target": target,
                    "instance_id": instance,
                    "startup_generation": startup,
                    "managed_target": None,
                    "provenance": "platform_confirmed",
                },
                "session": {
                    "instance_id": instance,
                    "native_session_id": session,
                    "binding_generation": digest([instance, startup, session]),
                    "provenance": "application_reported",
                },
                "invocation": {
                    "task_id": task,
                    "call_id": None,
                    "tool_name": None,
                    "input_sha256": digest(submitted_input),
                    "provenance": "application_reported",
                },
            },
            "event": {
                "name": "input.submit",
                "agent": {"adapter": adapter, "binding_id": target, "instance_id": task or instance},
                "session_id": session,
                "turn_id": turn,
                "input": submitted_input,
                "native": {},
            },
        }
        request["input_digest"] = "sha256:" + digest(request)
        reply = json.loads(run(provider, "--cli", traced_cli, input_text=json.dumps(request)))
        assert reply["status"] == expected_status, reply
        if expected_status == "error":
            return reply["error_code"]
        return reply["effects"][0]["reason_code"]

    run(aw, "install", "--bundle", bundle, "--prefix", prefix)
    run(
        aw, "config", "init", "--prefix", prefix, "--config", config, "--state-dir", state,
        "--qoder", root / "bin/qoder-fixture", "--template", bundle / "templates/ws-ckpt.json",
        "--template-var", f"PROVIDERS_DIR={provider.parent.parent}",
        "--template-var", f"WS_CKPT_CLI={traced_cli}",
    )
    run(aw, "config", "validate", "--config", config)
    data.write_text("original\n")
    run(ws_ckpt, "init", "--workspace", workspace)
    try:
        run(provider, "bind", "--agent", "qoder", "--workspace", workspace)
        assert not installed_skill.exists()
        submit("default-off", "ok")
        assert not call_log.exists() and snapshots() == {}, "default-off submission attempted a snapshot"
        manifest = installed_skill / "SKILL.md"
        bundled_manifest = provider.parent / "skills/ws-ckpt/SKILL.md"
        assert manifest.read_bytes() == bundled_manifest.read_bytes()
        assert json.loads(run(sys.executable, skill, "bind", "--workspace", workspace))["enabled"] is False
        custom_manifest = manifest.read_bytes() + b"\n# Local Skill customization\n"
        manifest.write_bytes(custom_manifest)
        print("PASS default off: installed bundled Skill and made zero checkpoint CLI calls", flush=True)

        assert json.loads(run(sys.executable, skill, "enable", cwd=workspace))["enabled"] is True
        submit("inside-workspace", "ok", "error", cwd=workspace)
        status = json.loads(run(sys.executable, skill, "status"))
        assert status["enabled"] is True, status
        assert status["last_result"] == "checkpoint_cwd_inside_workspace", status
        blocked = status["last_submission"]
        assert blocked["id"].startswith("aw-") and blocked["started_at"].endswith("+00:00"), status
        assert not call_log.exists() and snapshots() == {}, "unsafe launch invoked checkpoint CLI"
        print("PASS switch enabled inside workspace; Provider blocked the checkpoint CLI call", flush=True)

        submit("enabled", "ok", "error", "ok")
        assert manifest.read_bytes() == custom_manifest, "Provider replaced the existing Skill"
        enabled = snapshots()
        assert len(enabled) == 1, enabled
        snapshot_id, meta = next(iter(enabled.items()))
        assert meta["metadata"] == {"auto": True, "source": "aw", "event": "input.submit"}, meta
        assert call_log.read_text().splitlines() == ["checkpoint"]
        status = json.loads(run(sys.executable, skill, "status"))
        assert status["last_result"] in {
            f"checkpoint_created.{snapshot_id}", f"checkpoint_present.{snapshot_id}",
        }
        assert status["last_submission"]["id"] == snapshot_id, status
        assert status["last_submission"]["started_at_unix_ns"] > blocked["started_at_unix_ns"], status
        print("PASS input.submit created a real Btrfs snapshot", flush=True)

        disabled = json.loads(run(sys.executable, skill, "disable"))
        assert disabled["enabled"] is False, disabled
        assert disabled["last_submission"] == status["last_submission"], disabled
        data.write_text("manual snapshot contents\n")
        submit("disabled", "ok", "error", "ok", "ok")
        disabled_reason = submission_reason(
            "disabled-probe", "qoder", "qoder", "qoder-probe", "fixture-session", "disabled-probe",
        )
        assert disabled_reason == "checkpoint_disabled", disabled_reason
        assert call_log.read_text().splitlines() == ["checkpoint"], (
            "disabled submission invoked checkpoint CLI"
        )
        assert snapshots().keys() == enabled.keys(), "disabled submission added a snapshot"
        print("PASS checkpoint_disabled: zero additional checkpoint CLI calls and zero new snapshots", flush=True)

        run(ws_ckpt, "checkpoint", "--workspace", workspace, "--snapshot", "manual-save")
        assert "manual-save" in snapshots(), "manual snapshot was not registered"
        data.write_text("changed after manual snapshot\n")
        run(ws_ckpt, "rollback", "--workspace", workspace, "--snapshot", "manual-save")
        assert data.read_text() == "manual snapshot contents\n", "rollback did not restore file contents"
        print("PASS manual snapshot and rollback with automatic snapshots off", flush=True)

        run(provider, "bind", "--agent", "claude", "--workspace", workspace)
        run(
            provider, "policy", "enable", "--workspace", workspace,
            env={**os.environ, "WS_CKPT_AW_TARGET": "claude"},
        )
        scope_input = ("claude-sdk", "claude", "claude-root", "default", "1")
        data.write_text("first Scope contents\n")
        first_reason = submission_reason("first-submission", *scope_input, task="scope-one")
        assert first_reason.startswith("checkpoint_created."), first_reason
        first = first_reason.split(".", 1)[1]
        assert submission_reason("retry", *scope_input, task="scope-one") == f"checkpoint_present.{first}"
        data.write_text("second Scope contents\n")
        second_reason = submission_reason("second-submission", *scope_input, task="scope-two")
        assert second_reason.startswith("checkpoint_created."), second_reason
        second = second_reason.split(".", 1)[1]
        assert first != second and {first, second} <= snapshots().keys()
        for snapshot, content in ((first, "first Scope contents\n"), (second, "second Scope contents\n")):
            run(ws_ckpt, "rollback", "--workspace", workspace, "--snapshot", snapshot)
            assert data.read_text() == content, snapshot
        print("PASS Scope one retry reused its snapshot; Scope two created a separate restorable snapshot", flush=True)

        current = root / "launch/current"
        other = root / "launch/other-workspace"
        ordinary = root / "launch/ordinary-directory"
        for path in (other, ordinary):
            path.mkdir()
            (path / "data.txt").write_text(f"{path.name}\n")
        run(ws_ckpt, "init", "--workspace", other)

        def point_current_at(path: Path) -> None:
            current.unlink(missing_ok=True)
            current.symlink_to(path)

        def alias_submission(turn: str, *, expected_status: str = "ok") -> str:
            return submission_reason(
                turn, "qoder", "qoder", "alias-probe", "alias-session", turn,
                expected_status=expected_status,
            )

        def assert_needs_confirmation(turn: str) -> None:
            result = alias_submission(turn, expected_status="error")
            assert result == "checkpoint_workspace_confirmation_required", result
            status = json.loads(run(sys.executable, skill, "status"))
            assert status["last_result"] == result, status

        point_current_at(workspace)
        run(provider, "bind", "--agent", "qoder", "--workspace", current)
        assert json.loads(run(sys.executable, skill, "enable"))["enabled"]
        previous_a = snapshots()
        previous_b = snapshots(other)
        previous_calls = call_log.read_text()

        point_current_at(other)
        assert_needs_confirmation("retarget-b")
        assert snapshots().keys() == previous_a.keys()
        assert snapshots(other).keys() == previous_b.keys()
        assert call_log.read_text() == previous_calls
        print("PASS alias retargeted to B: neither workspace gained a snapshot", flush=True)

        point_current_at(ordinary)
        assert_needs_confirmation("retarget-ordinary")
        assert ordinary.is_dir() and not ordinary.is_symlink()
        assert sorted(path.name for path in ordinary.iterdir()) == ["data.txt"]
        assert (ordinary / "data.txt").read_text() == "ordinary-directory\n"
        assert call_log.read_text() == previous_calls
        print("PASS alias retargeted to a regular directory: no snapshot request or migration", flush=True)

        point_current_at(workspace)
        run(ws_ckpt, "rollback", "--workspace", workspace, "--snapshot", "manual-save")
        result = alias_submission("after-normal-rollback")
        assert result.startswith("checkpoint_created."), result
        assert result.split(".", 1)[1] in snapshots()
        print("PASS ordinary rollback kept automatic snapshots active", flush=True)

        original_status = json.loads(
            run(ws_ckpt, "status", "--workspace", workspace, "--format", "json")
        )
        run(ws_ckpt, "recover", "--workspace", workspace, "--force")
        run(ws_ckpt, "init", "--workspace", workspace)
        current_status = json.loads(
            run(ws_ckpt, "status", "--workspace", workspace, "--format", "json")
        )
        assert current_status["workspaces"][0]["ws_id"] == original_status["workspaces"][0]["ws_id"]
        previous_calls = call_log.read_text()
        assert_needs_confirmation("after-re-registration")
        assert snapshots() == {} and call_log.read_text() == previous_calls
        assert json.loads(run(sys.executable, skill, "enable"))["enabled"]
        assert alias_submission("after-reconfirmation").startswith("checkpoint_created.")
        print("PASS same-path re-registration requires re-enabling automatic snapshots", flush=True)
    finally:
        if (state / "aw.sock").is_socket():
            run(aw, "service", "stop", "--config", config)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
