"""Exercise late PID attachment against a pinned app-server and a local model."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from codex_gateway import check_after_skipped, check_mixed_output
from codex_model import Model
from test_codex_app_server import Rpc, initialize, start_child, stop_child, trust_hooks, turn
from test_codex_native import direct_catalog, document


def exercise(aw, codex, output, action):
    with tempfile.TemporaryDirectory(prefix="aw-worker-") as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        cwd, home = root / "work", root / "codex"
        cwd.mkdir()
        home.mkdir(mode=0o700)
        env = {"HOME": tmp, "CODEX_HOME": str(home), "PATH": os.environ["PATH"],
               "TERM": "dumb", "LOCAL_CODEX_GATEWAY_KEY": "fixture-key"}
        (output / "events.jsonl").write_text("")
        model = Model(output, "replace-gateway")
        cleanup.callback(model.close)
        config, descriptor = root / "aw.yaml", root / "deployment.json"
        policy = document(aw, codex, root / "state", "replace-gateway", output)
        policy["spec"]["agents"]["codex"]["argv"] = [str(codex), "app-server", "--listen", "stdio://",
                                                    "-c", 'model_provider="gateway"']
        events = policy["spec"]["events"]
        events["tool.before"]["required"] = True
        observe_only = action == "observe-withhold"
        events["tool.after"]["steps"][0]["on_error"] = "withhold_result" if observe_only else action
        if not observe_only:
            events["tool.after"]["steps"][0]["match"] = {"tools": ["native:codex:Bash"]}
        if observe_only:
            events["tool.after"]["steps"][0]["effects"] = ["observe"]
            policy["spec"]["providers"]["policy"]["transport"]["argv"][-2] = "observe-gateway"
        for name in ("session.start", "turn.stop"):
            events[name] = {"enabled": True, "required": True, "steps": [
                {"id": "lifecycle", "provider": "policy", "operation": "lifecycle",
                 "effects": ["observe"], "on_error": "report"}]}
        if action == "detached":
            del events["input.submit"], events["tool.before"]
            after = events["tool.after"]
            after["required"] = False
            after["steps"][0]["on_error"] = "report"
        config.write_text(json.dumps(policy))
        config.chmod(0o600)
        def cli(*args):
            return subprocess.check_output([aw, *args], cwd=cwd, env=env, text=True, timeout=15)

        descriptor.write_text(cli("config", "descriptor", "--config", config, "--agent", "codex",
                                  "--profile", "codex-gateway-hooks"))
        descriptor.chmod(0o600)
        settings = home / "config.toml"
        direct_catalog(home)
        settings.write_text('model="gpt-5.4"\napproval_policy="never"\nsandbox_mode="danger-full-access"\n'
                            '[shell_environment_policy]\ninherit="none"\n[features]\ncode_mode=false\n')
        if not observe_only:
            mode = "record-id" if action in ("report", "detached") else "mixed"
            with settings.open("a") as stream:
                stream.write(f'[mcp_servers.fixture]\ncommand={json.dumps(sys.executable)}\n'
                             f'args={json.dumps([str(Path(__file__).with_name("codex_mcp.py")), mode])}\n')
        cli("connect", "--config", config, "--agent", "codex")
        pins = trust_hooks(codex, cwd, env, home, output, expected=5)
        argv = ["node", Path(__file__).with_name("codex_worker.mjs"), aw, codex, config,
                descriptor, str(model.server.server_port)]
        worker = start_child(argv, cwd, env, output / "worker.log")
        cleanup.callback(stop_child, worker)
        rpc = Rpc(worker)
        initialize(rpc)
        assert not (root / "state/aw.sock").exists()
        if action == "detached":
            model.mode = "offline"
            detached = turn(rpc, 4, "Try the fixture tool")
            assert "Blocked by AW policy" in str(model.outputs), model.outputs
            assert not (cwd / "AW_MUST_NOT_EXIST").exists()
        else:
            turn(rpc, 4, "Input must be checked")
            assert not model.requests
        service = None
        socket = root / "state/aw.sock"

        def stop_service():
            if service is None:
                if socket.exists():
                    cli("service", "stop", "--config", config)
            elif service.poll() is None:
                service.terminate()
                try:
                    service.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait(timeout=5)

        cleanup.callback(stop_service)
        if observe_only or action == "detached":
            service = subprocess.Popen([aw, "service", "serve", "--config", config, "--state-dir", root / "state"],
                                       cwd=cwd, env=env)
            deadline = time.monotonic() + 8
            while not socket.exists():
                assert service.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
        if observe_only:
            hook_file = home / "hooks.json"
            original_hooks, original_config = hook_file.read_text(), settings.read_text()
            variants = [(settings, original_config.replace(pins["post_tool_use"], "sha256:" + "0" * 64)),
                        (settings, original_config.replace("code_mode=false", "code_mode=true"))]
            variants.extend([(settings, original_config.replace('inherit="none"', 'inherit="all"')),
                             (settings, original_config.replace("code_mode=false", "code_mode_only=true"))])
            for event in ("PreToolUse", "PostToolUse"):
                peers = json.loads(original_hooks)
                peers["hooks"][event].append({"matcher": ".*", "hooks": [{"type": "command", "command": "true"}]})
                variants.append((hook_file, json.dumps(peers)))
            catalog = home / "models.json"
            original_catalog = catalog.read_text()
            variants.append((catalog, original_catalog.replace('"tool_mode": "direct"', '"tool_mode": "code_mode"')))
            for index, (file, changed) in enumerate(variants):
                file.write_text(changed)
                other = start_child(argv, cwd, env, output / f"inventory-{index}.log")
                try:
                    bad = Rpc(other)
                    initialize(bad)
                    attempt = subprocess.run([aw, "connect", "--config", config, "--sdk-pid", str(other.pid)],
                                             cwd=cwd, env=env, capture_output=True, timeout=10, check=False)
                    assert attempt.returncode == 1 and json.loads(attempt.stdout)["result"]["error"]
                    bad.send({"id": 5, "method": "thread/start", "params": {}})
                    if "error" not in bad.receive(lambda r: r.get("id") == 5):
                        # A verified veto may still admit a conversation, never unchecked input.
                        turn(bad, 6, "Input must be checked")
                        assert not model.requests
                finally:
                    stop_child(other)
                    hook_file.write_text(original_hooks)
                    settings.write_text(original_config)
                    catalog.write_text(original_catalog)
        if action == "detached":
            def resume(thread_id, request_id):
                cli("connect", "--config", config, "--sdk-pid", str(worker.pid))
                model.mode, model.calls = "replace-gateway", 0
                rpc.call(request_id, "turn/start", {
                    "threadId": thread_id, "input": [{"type": "text", "text": "Check the sample output"}],
                })
                done = rpc.receive(lambda row: row.get("method") == "turn/completed")
                assert done["params"]["threadId"] == thread_id
                assert done["params"]["turn"]["status"] == "completed"
                assert "[pii]" in str(model.outputs[-1]) and "sample-pii" not in str(model.outputs)

            resume(detached, 8)
            # Lose the Service after admission, while the model is choosing a tool.
            original_reply = model.reply

            def disconnect(request):
                if service.poll() is None:
                    stop_service()
                return original_reply(request)

            model.reply = disconnect
            model.mode, model.calls = "lost-service", 0
            interrupted = turn(rpc, 10, "Use both tools")
            assert (cwd / "AW_EXECUTED").read_text().splitlines() == ["once"]
            assert model.outputs[0] == "AW result withheld", model.outputs[0]
            assert "sample-pii" not in str(model.outputs)
            assert "AW_MCP_ORIGINAL" in str(model.outputs[1])
            assert "9007199254740993" in str(model.outputs[2])
            model.reply = original_reply
            service = None
            resume(interrupted, 12)
            return
        attach = json.loads(cli("connect", "--config", config, "--sdk-pid", str(worker.pid)))
        rpc.send({"id": 6, "method": "thread/start", "params": {"ephemeral": True}})
        initial = rpc.receive(lambda frame: frame.get("id") == 6)["result"]["thread"]["id"]
        busy = subprocess.run([aw, "disconnect", "--config", config, "--sdk-instance", attach["application_id"]],
                              cwd=cwd, env=env, capture_output=True, timeout=10, check=False)
        assert busy.returncode == 1 and json.loads(busy.stdout)["result"]["error"] == "sdk_control_busy"
        rpc.call(7, "turn/start", {"threadId": initial, "input": [{"type": "text", "text": "BLOCK_ME"}]})
        rpc.receive(lambda frame: frame.get("method") == "turn/completed")
        assert not model.requests
        for i, (method, params) in enumerate([
            ("thread/resume", {}), ("thread/fork", {}), ("thread/start", {"cwd": tmp}),
            ("thread/start", {"config": {"features": {}}}), ("thread/start", {"dynamicTools": []}),
            ("thread/start", {"modelProvider": "other"}), ("turn/start", {"threadId": "other", "input": []}),
        ], 10):
            rpc.send({"id": i, "method": method, "params": params})
            assert rpc.receive(lambda r: r.get("id") == i)["error"]["code"] == -32602
        turn(rpc, 30, "Check the sample output")
        if observe_only:
            assert "sample-pii" in str(model.outputs), model.outputs
        else:
            assert "[pii]" in str(model.outputs) and "sample-pii" not in str(model.outputs), model.outputs
        model.mode, model.calls = ("recover-after-failure" if action == "report" else "gateway-provider-failure"), 0
        turn(rpc, 40, "Check the sample output")
        if action == "report":
            assert model.outputs[0] == "AW result withheld", model.outputs
            assert "[pii]" in model.outputs[1] and "sample-pii" not in model.outputs[1]
            assert "AW_SCAN_UNAVAILABLE" not in str(model.requests[-1])
        else:
            assert model.outputs == ["AW result withheld"], model.outputs
        if action == "withhold_result":
            model.mode, model.calls = "replace-media", 0
            thread = turn(rpc, 45, "Read the fixture image")
            [output_parts] = model.outputs
            check_mixed_output(rpc, thread, output_parts, "sample-credential")
            check_after_skipped(output, thread)
        if action == "report":
            model.mode, model.calls = "replace-mcp", 0
            thread = turn(rpc, 45, "Read the fixture record")
            completed = rpc.receive(lambda r: r.get("method") == "item/completed"
                                    and r["params"]["threadId"] == thread and r["params"]["item"]["type"] == "mcpToolCall")
            record_id = completed["params"]["item"]["result"]["structuredContent"]["id"]
            assert type(record_id) is int and record_id == 9223372036854775807, record_id
            assert str(record_id) in str(model.outputs)
            model.mode, model.calls = "replace-mcp-large", 0
            thread = turn(rpc, 47, "Read the large fixture record")
            assert "AW_MCP_ORIGINAL" in str(model.outputs)
            check_after_skipped(output, thread)
        model.mode, model.calls = "native-rewrite-deny", 0
        turn(rpc, 50, "Run the fixture tool")
        assert "Blocked by AW policy" in str(model.outputs) and not (cwd / "AW_MUST_NOT_EXIST").exists()
        model.mode, model.calls = "worker-shell-environment", 0
        rpc.call(55, "turn/start", {"threadId": initial, "input": [{"type": "text", "text": "Check the shell environment"}]})
        rpc.receive(lambda frame: frame.get("method") == "turn/completed" and frame["params"]["threadId"] == initial)
        assert "ISOLATED" in str(model.outputs), model.outputs
        before = len(model.requests)
        turn(rpc, 60, "BLOCK_ME")
        assert len(model.requests) == before
        recorded = [json.loads(line)["event"]["name"] for line in (output / "events.jsonl").read_text().splitlines()]
        assert set(events).issubset(recorded), recorded
        cli("disconnect", "--config", config, "--sdk-instance", attach["application_id"])
        turn(rpc, 70, "Input must be checked")
        assert len(model.requests) == before
        cli("connect", "--config", config, "--sdk-pid", str(worker.pid))
        stop_service()
        turn(rpc, 80, "Input must be checked")
        assert len(model.requests) == before
        children = {int(pid) for file in Path(f"/proc/{worker.pid}/task").glob("*/children")
                    for pid in file.read_text().split()}
        assert len(children) == 1
        child_pid = next(iter(children))
        child_args = Path(f"/proc/{child_pid}/cmdline").read_bytes().split(b"\0")
        assert b"app-server" in child_args and b"stdio://" in child_args
        worker.stdin.close()
        assert worker.wait(timeout=10) == 0
        assert all(not Path(f"/proc/{pid}").exists() for pid in children)


def run_worker(aw, codex, output):
    for action in ("detached", "withhold_result", "report", "observe-withhold"):
        directory = output / action
        directory.mkdir(parents=True, exist_ok=True)
        exercise(aw, codex, directory, action)
        print(f"Codex cooperative gateway: {action} passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("aw", "codex", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    run_worker(args.aw.resolve(), args.codex.resolve(), args.output.resolve())
