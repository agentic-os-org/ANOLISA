"""Run the PID-attach regression with Claude Agent SDK 0.2.88, mcp>=1.26,<2 and AW wheels."""

import argparse
import asyncio
from http.server import ThreadingHTTPServer
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from threading import Thread

AW_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(AW_ROOT / "tests"))
from sdk_resident import attach_claude_worker


def require_mcp() -> None:
    try:
        installed = version("mcp")
    except PackageNotFoundError:
        installed = "missing"
    release = re.match(r"1\.(\d+)(?:\.|$)", installed)
    if not release or int(release[1]) < 26:
        raise SystemExit(f"resident_pretool requires 'mcp>=1.26,<2' for the test MCP server (found {installed})")


async def worker(root: Path, transport: str, malformed_reason: bool) -> None:
    from aw_sdk_claude import ResidentClaude, create_sdk_mcp_server
    from aw_sdk_claude._native.aw_claude import CallbackFailure
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, tool

    sys.path.insert(0, str(AW_ROOT / "crates/aw-cli/tests/fixtures/claude-sdk"))
    import native_worker as gateway

    calls = []

    @tool("touch", "Return a marker", {"value": str})
    async def touch(arguments: dict) -> dict:
        calls.append(arguments)
        return {"content": [{"type": "text", "text": "managed tool completed"}]}

    resident = ResidentClaude.from_config(
        str(root / "aw.json"), target="app", descriptor_file=str(root / "descriptor.json")
    )
    resident.listen()
    (root / "application-started").touch()
    gateway.ORIGINAL = "native tool completed"
    turns = []
    observed_results = set()
    try:
        with ThreadingHTTPServer(("localhost", 0), gateway.Handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                client = resident.create_client(ClaudeAgentOptions(
                    cwd=str(root), model="claude-sonnet-4-6", max_turns=2,
                    tools=["Bash"], allowed_tools=["Bash", "mcp__local__touch"], setting_sources=[],
                    mcp_servers={"local": create_sdk_mcp_server("local", tools=[touch])},
                    env={"ANTHROPIC_API_KEY": "fixture", "CLAUDE_CONFIG_DIR": str(root / "profile"),
                         "ANTHROPIC_BASE_URL": f"http://{server.server_address[0]}:{server.server_port}"},
                ))
                async with client:
                    assert (client._aw_relay is None) == (transport == "direct")
                    for case in ("deny-bash", "allow-bash", "allow-mcp"):
                        gateway.BASH = case != "allow-mcp"
                        start = len(gateway.REQUESTS)
                        await client.query(case)
                        reply, = [m async for m in client.receive_response() if isinstance(m, ResultMessage)]
                        assert not reply.is_error and reply.result == "done"
                        requests = [r for r in gateway.REQUESTS[start:] if "messages" in r]
                        assert len(requests) == 2, case
                        blocks = [b for m in requests[-1]["messages"] if isinstance(m["content"], list)
                                  for b in m["content"]]
                        result, = [b for b in blocks if b["type"] == "tool_result"
                                   and b["tool_use_id"] not in observed_results]
                        observed_results.add(result["tool_use_id"])
                        call, = [b for b in blocks if b["type"] == "tool_use"
                                 and b["id"] == result["tool_use_id"]]
                        assert call["name"] == ("Bash" if gateway.BASH else "mcp__local__touch")
                        assert bool(result.get("is_error")) == (case == "deny-bash")
                        expected = {"deny-bash": "AW could not confirm this tool check",
                                    "allow-bash": gateway.ORIGINAL, "allow-mcp": "managed tool completed"}
                        assert expected[case] in str(result["content"]), (case, result)
                        assert (root / "effect").exists() == (case != "deny-bash")
                        assert len(calls) == int(case == "allow-mcp")
                        proc = client._transport.delegate._process
                        assert proc.returncode is None
                        turns.append({"case": case, "session_id": reply.session_id, "cli_pid": proc.pid,
                                      "worker_pid": os.getpid(), "tool_result": result})
                    gateway.BASH = True
                    (root / "effect").unlink()
                    invalid = {"unexpected": True}
                    if malformed_reason:
                        invalid = {"hookSpecificOutput": {
                            "hookEventName": "PreToolUse", "permissionDecision": "deny",
                            "permissionDecisionReason": 7,
                        }}
                    (root / "native-reply").write_text(json.dumps(invalid))
                    await client.query("malformed-bash")
                    try:
                        async for _ in client.receive_response():
                            pass
                    except CallbackFailure:
                        assert client._aw_bridge.stopped
                    else:
                        raise AssertionError("malformed native decision left the client usable")
                    requests = len(gateway.REQUESTS)
                    try:
                        await client.query("after-stop")
                    except RuntimeError:
                        pass
                    else:
                        raise AssertionError("stopped client accepted another query")
                    assert len(gateway.REQUESTS) == requests
                    assert not (root / "effect").exists()
            finally:
                server.shutdown()
                thread.join()
    finally:
        await resident.close()
    assert turns[0]["session_id"]
    for key in ("session_id", "cli_pid", "worker_pid"):
        assert len({turn[key] for turn in turns}) == 1, key
    (root / "turns.json").write_text(json.dumps(turns))


def run(aw: Path, root: Path, transport: str, malformed_reason: bool) -> None:
    root.mkdir(mode=0o700)
    config = root / "aw.json"
    document = json.loads((AW_ROOT / "sdk/tests/fixtures/deployment.json").read_text())["configuration"]
    spec = document["spec"]
    spec["daemon"].update(state_dir=str(root / "s"), startup="on_demand")
    spec["agents"]["app"] = {"adapter": "claude-sdk",
                             "argv": [sys.executable, "-m", "aw_claude", "--", __file__]}
    if transport == "direct":
        spec["agents"]["app"]["claude_sdk"] = {"model_transport": "direct"}
    provider = root / "check.py"
    provider.write_text(
        'import json, sys\nfrom pathlib import Path\n'
        'event = json.load(sys.stdin)\n'
        'with Path("checks").open("a") as out: print(event["tool"]["name"], file=out)\n'
        'if len(Path("checks").read_text().splitlines()) == 1: sys.exit(9)\n'
        'print("false")\n'
    )
    spec["providers"] = {"guard": {"timeout_ms": 1000, "max_output_bytes": 4096,
                                    "transport": {"type": "stdio", "location": "agent",
                                                  "argv": [sys.executable, str(provider)]}}}
    spec["events"] = {"tool.before": {"enabled": True, "required": True, "steps": [{
        "id": "guard", "provider": "guard", "effects": ["observe", "block"], "on_error": "block"
    }]}}
    (root / "native-reply").write_text("{}")
    spec["providers"]["native"] = {
        "protocol": "native-hook/v1alpha1", "config": {}, "timeout_ms": 1000, "max_output_bytes": 4096,
        "transport": {"type": "stdio", "location": "agent",
                      "argv": ["/bin/sh", "-c", "cat >/dev/null && cat native-reply"]},
    }
    spec["events"]["tool.before"]["steps"].append(
        {"id": "native", "provider": "native", "native": {}, "on_error": "block"}
    )
    config.write_text(json.dumps(document))
    config.chmod(0o600)
    environment = dict(os.environ, CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                       CLAUDE_CONFIG_DIR=str(root / "config"), IS_SANDBOX="1")

    def command(*args: str) -> dict:
        data = subprocess.check_output([str(aw), *args, "--config", str(config)],
                                       env=environment, timeout=15)
        return json.loads(data)

    descriptor = root / "descriptor.json"
    descriptor.write_text(json.dumps(command("config", "descriptor", "--agent", "app",
                                             "--profile", "claude-resident-hooks")))
    descriptor.chmod(0o400)
    worker_command = [sys.executable, __file__, "--worker", "--output", str(root),
                      "--transport", transport]
    if malformed_reason:
        worker_command.append("--malformed-reason")
    with (root / "stderr.log").open("w") as log, subprocess.Popen(
        worker_command, cwd=root, env=environment, start_new_session=True, stderr=log
    ) as process:
        try:
            attach_claude_worker(process, aw, config, root, environment)
            assert process.wait(timeout=90) == 0, (root / "stderr.log").read_text()
            attached = json.loads((root / "attach.json").read_text())["result"]["handle"]
            turns = json.loads((root / "turns.json").read_text())
            assert attached["key"]["owner"]["pid"] == process.pid == turns[0]["worker_pid"]
            status = command("service", "status")["result"]
            invocations = status["resources"]["usage"]["invocations"]
            assert status["bindings"] == status["events"] == invocations == 0
            checks = (root / "checks").read_text().splitlines()
            assert checks == ["bash", "bash", "mcp__local__touch", "bash"], checks
            records = [json.loads(line)["record"] for path in (root / "s/journal").glob("*.jsonl")
                       for line in path.read_text().splitlines()]
            failures = [r for r in records if r.get("phase") == "completed" and r.get("status") == "error"]
            assert len(failures) == 1 and failures[0]["failure_action"] == "block", failures
            assert failures[0]["call"]["process"]["exit_code"] == 9, failures
            native = [r for r in records if r.get("phase") == "completed" and r.get("kind") == "native"]
            assert len(native) == 3 and all(r["call"]["process"]["exit_code"] == 0 for r in native)
            sdk = Path(__import__("claude_agent_sdk").__file__).parent
            print(json.dumps({"transport": transport, "attached_pid": process.pid,
                              "sdk": version("claude-agent-sdk"), "cli": subprocess.check_output(
                                  [sdk / "_bundled/claude", "--version"], text=True).strip(),
                              "turns": turns, "descriptor_mode": oct(descriptor.stat().st_mode & 0o777),
                              "malformed_native_stopped": True, "malformed_reason": malformed_reason,
                              "provider_failure": failures[0], "bindings": status["bindings"],
                              "events": status["events"], "invocations": invocations}))
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            subprocess.run([aw, "service", "stop", "--config", str(config)], env=environment,
                           stdout=subprocess.DEVNULL, timeout=15)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--aw", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--transport", required=True, choices=("relay", "direct"))
    parser.add_argument("--malformed-reason", action="store_true",
                        help="return a denial with a non-string reason in the final turn")
    parser.add_argument("--worker", action="store_true")
    args = parser.parse_args()
    require_mcp()
    if args.worker:
        asyncio.run(worker(args.output, args.transport, args.malformed_reason))
    else:
        run(args.aw.resolve(), args.output.resolve(), args.transport, args.malformed_reason)
