"""Pinned Codex app-server stdio acceptance with one AW policy and a local model."""

import argparse
from collections.abc import Callable
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import tempfile
import time

from codex_model import Model
from test_codex_native import (
    direct_catalog,
    document,
    model_settings,
    native_environment,
    native_workspace,
    prepare_native,
    run,
)


class Rpc:
    def __init__(self, child):
        self.child = child
        self.buffer = b""
        self.pending = []

    def send(self, frame):
        self.child.stdin.write(json.dumps(frame).encode() + b"\n")
        self.child.stdin.flush()

    def receive(self, predicate, timeout=45):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for index, frame in enumerate(self.pending):
                if predicate(frame):
                    return self.pending.pop(index)
            readable, _, _ = select.select([self.child.stdout], [], [], 0.2)
            if not readable:
                continue
            data = os.read(self.child.stdout.fileno(), 65536)
            if not data:
                raise RuntimeError(f"app-server closed: {self.child.poll()}")
            self.buffer += data
            while b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                if line:
                    self.pending.append(json.loads(line))
        raise TimeoutError("app-server response timeout")

    def call(self, request_id, method, params):
        self.send({"id": request_id, "method": method, "params": params})
        frame = self.receive(lambda item: item.get("id") == request_id)
        if "error" in frame:
            raise RuntimeError(f"{method}: {frame['error']}")
        return frame["result"]


def worker_args(description: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    for arg in ("aw", "codex", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    return parser.parse_args()


def gateway_environment(root: Path, home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"], "HOME": str(root), "CODEX_HOME": str(home),
        "TERM": "dumb", "LOCAL_CODEX_GATEWAY_KEY": "fixture-key",
    }


def gateway_cli(aw: Path, cwd: Path, env: dict[str, str]) -> Callable[..., str]:
    def cli(*args: str | Path) -> str:
        return subprocess.check_output([aw, *args], cwd=cwd, env=env, text=True, timeout=15)

    return cli


def write_descriptor(
    cli: Callable[..., str], config: Path, policy: dict, descriptor: Path, profile: str
) -> None:
    config.write_text(json.dumps(policy))
    config.chmod(0o600)
    descriptor.write_text(
        cli("config", "descriptor", "--config", config, "--agent", "codex", "--profile", profile)
    )
    descriptor.chmod(0o600)


def start_child(argv, workspace, environment, stderr_path):
    with stderr_path.open("wb") as stderr:
        return subprocess.Popen(argv, cwd=workspace, env=environment, start_new_session=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)


def stop_child(child, timeout=5):
    try:
        try:
            child.stdin.close()
        except BrokenPipeError:
            pass
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=timeout)
        finally:
            child.stdout.close()


def initialize(rpc):
    rpc.call(0, "initialize", {"clientInfo": {"name": "aw_native_test", "version": "0.1"},
                               "capabilities": {"experimentalApi": True}})
    rpc.send({"method": "initialized"})


def trust_hooks(codex, workspace, environment, home, output, expected=3):
    child = start_child([str(codex), "app-server"], workspace, environment,
                        output / "inventory-stderr.log")
    try:
        rpc = Rpc(child)
        initialize(rpc)
        rows = rpc.call(1, "hooks/list", {"cwds": [str(workspace)]})["data"]
        hooks = rows[0]["hooks"]
        assert len(hooks) == expected and not rows[0]["errors"], rows
        with (home / "config.toml").open("a") as config:
            for hook in hooks:
                config.write(f'\n[hooks.state.{json.dumps(hook["key"])}]\n')
                config.write(f'trusted_hash = {json.dumps(hook["currentHash"])}\n')
        return {hook["key"].rsplit(":", 3)[1]: hook["currentHash"] for hook in hooks}
    finally:
        stop_child(child)


def turn(rpc, request_id, prompt, **thread_options):
    thread = rpc.call(request_id, "thread/start", {"ephemeral": True, **thread_options})["thread"]["id"]
    rpc.call(request_id + 1, "turn/start", {"threadId": thread,
                                            "input": [{"type": "text", "text": prompt, "text_elements": []}]})
    done = rpc.receive(lambda frame: frame.get("method") == "turn/completed"
                       and frame.get("params", {}).get("threadId") == thread, timeout=60)
    assert done["params"]["turn"]["status"] == "completed", done
    return thread


def exercise_compaction(aw: Path, codex: Path) -> None:
    with tempfile.TemporaryDirectory() as temp, ExitStack() as cleanup:
        root = Path(temp)
        home, work, state = native_workspace(root)
        env = {"PATH": os.environ["PATH"], "HOME": temp, "CODEX_HOME": str(home), "TERM": "dumb"}
        model = Model(root, "replace")
        cleanup.callback(model.close)
        model.calls = 1
        observations_at_send = []
        reply = model.reply
        log = root / "events.jsonl"

        def record_order(request: dict) -> list[dict]:
            observations_at_send.append(len(log.read_text().splitlines()) if log.exists() else 0)
            return reply(request)

        model.reply = record_order
        (home / "config.toml").write_text(
            'model_auto_compact_token_limit=1\nmodel="gpt-5.4"\nmodel_provider="fixture"\napproval_policy="never"\n'
            '[model_providers.fixture]\nname="fixture"\nwire_api="responses"\n'
            f'base_url="http://127.0.0.1:{model.server.server_port}/v1"\n'
            'requires_openai_auth=false\nsupports_websockets=false\n'
        )
        policy = document(aw, codex, state, "compact", root)
        policy["spec"]["agents"]["codex"]["argv"] = [str(codex), "app-server"]
        policy["spec"]["events"] = {}
        manifest = {
            "apiVersion": "aw-provider-capabilities/v1alpha1", "version": "1",
            "capabilities": {"save_context": {
                "modes": ["best_effort"], "tool_class": "all",
                "bindings": [
                    {"id": op, "event": "compact.before", "operation": op, "effects": ["observe"]}
                    for op in ("fail", "observe")
                ],
            }},
        }
        deployment = root / "aw.deployment.json"
        deployment.write_text(json.dumps({
            "apiVersion": "aw-deployment/v1alpha1", "configuration": policy,
            "capabilities": {"policy": manifest},
        }))
        config = root / "aw.yaml"
        config.write_text("apiVersion: aw/v1alpha2\nproviders:\n  policy:\n    save_context: best_effort\n")
        deployment.chmod(0o600)
        config.chmod(0o600)
        options = ["--config", str(config)]
        run([aw, "connect", *options, "--agent", "codex"], work, env, root)
        rejected = run([aw, "run", *options, "--agent", "codex"], work, env, root, expected=1)
        assert "needs native trust review" in rejected, rejected
        trust_hooks(codex, work, env, home, root, expected=4)
        child = start_child([aw, "run", *options, "--agent", "codex"], work, env, root / "stderr")
        cleanup.callback(run, [aw, "service", "stop", *options], work, env, root)
        cleanup.callback(stop_child, child)
        rpc = Rpc(child)
        initialize(rpc)
        session = turn(rpc, 2, "Return the fixture text.")
        assert not log.exists()
        operations = set()

        for index, trigger in enumerate(("automatic", "manual")):
            before = len(model.requests)
            if trigger == "automatic":
                rpc.call(4, "turn/start", {"threadId": session, "input": [
                    {"type": "text", "text": "Continue.", "text_elements": []}
                ]})
            else:
                rpc.call(5, "thread/compact/start", {"threadId": session})
            done = rpc.receive(lambda frame: frame.get("method") == "turn/completed")
            compact = done["params"]["turn"]
            assert compact["status"] == "completed", compact
            rows = [json.loads(line) for line in log.read_text().splitlines()]
            assert len(rows) == (index + 1) * 2
            assert observations_at_send[before] == len(rows)
            first, second = rows[-2:]
            assert [first["operation"], second["operation"]] == ["fail", "observe"]
            event = first["event"]
            assert event == second["event"]
            assert "compaction_context" not in event
            for row in (first, second):
                assert row["api_version"] == "aw-provider/v1alpha2"
                assert row["identity"]["session"]["native_session_id"] == session
            assert event["session_id"] == session and event["turn_id"] == compact["id"]
            assert event["native"] == {} and event["compaction"]["trigger"] == trigger
            operations.add(event["compaction"]["id"])
        assert len(operations) == 2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--aw", type=Path, required=True)
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    version = prepare_native(args)
    assert version == f"codex-cli {args.expected_version}", version
    exercise_compaction(args.aw, args.codex)
    with tempfile.TemporaryDirectory(prefix="aw-codex-app-") as temporary, ExitStack() as cleanup:
        root = Path(temporary)
        home, workspace, state = native_workspace(root)
        model = Model(args.output, "replace")
        cleanup.callback(model.close)
        environment = native_environment(root, home)
        native = model_settings(model.server.server_port, "gpt-5.4")
        if args.expected_version == "0.166.0":
            native = direct_catalog(home) + native
        (home / "config.toml").write_text(native)
        policy = document(args.aw, args.codex, state, "replace", args.output)
        policy["spec"]["agents"]["codex"]["argv"] = [str(args.codex), "app-server"]
        policy["spec"]["events"]["tool.before"]["required"] = True
        config = root / "aw.json"
        config.write_text(json.dumps(policy))
        run([str(args.aw), "config", "validate", "--config", str(config)], workspace, environment, args.output)
        run([str(args.aw), "connect", "--config", str(config), "--agent", "codex"],
            workspace, environment, args.output)
        pins = trust_hooks(args.codex, workspace, environment, home, args.output)
        child = start_child([str(args.aw), "run", "--config", str(config), "--agent", "codex"],
                            workspace, environment, args.output / "aw-stderr.log")
        try:
            rpc = Rpc(child)
            initialize(rpc)
            if args.expected_version == "0.166.0":
                status = rpc.call(20, "remoteControl/status/read", {})
                assert status["status"] == "disabled", status
            rows = rpc.call(1, "hooks/list", {"cwds": [str(workspace)]})["data"]
            assert all(h["trustStatus"] == "trusted" for h in rows[0]["hooks"]), rows
            turn(rpc, 2, "Run the fixture tool exactly once.")
            assert model.outputs == ["AW_REDACTED_RESULT"], model.outputs
            model.mode = "native-rewrite-deny"
            model.calls = 0
            model.outputs = []
            turn(rpc, 4, "Run the fixture tool exactly once.")
            assert "Blocked by AW policy" in json.dumps(model.outputs), model.outputs
            assert not (workspace / "AW_MUST_NOT_EXIST").exists()
            requests_before = len(model.requests)
            turn(rpc, 6, "BLOCK_ME")
            assert len(model.requests) == requests_before, "blocked prompt reached model"
            events = [json.loads(line) for line in (args.output / "events.jsonl").read_text().splitlines()]
            assert any(event["operation"] == "record" for event in events), events
            assert any(event["operation"] == "scan" for event in events), events
            assert any(event["operation"] == "scan_prompt" for event in events), events
        finally:
            try:
                stop_child(child)
            finally:
                run([str(args.aw), "service", "stop", "--config", str(config)], workspace, environment, args.output)
        if args.expected_version == "0.166.0":
            from codex_gateway import exercise_gateway
            exercise_gateway(args, root, workspace, environment, pins, model)
            from test_codex_worker import run_worker
            run_worker(args.aw, args.codex, args.output / "cooperative")
    (args.output / "result.json").write_text(json.dumps({
        "version": version, "entrypoint": "app-server stdio", "output_replaced": True,
        "gateway_checked": args.expected_version == "0.166.0",
        "cooperative_checked": args.expected_version == "0.166.0", "code_blocked": True, "prompt_blocked": True,
        "cleaned": not root.exists()}, indent=2))
    print(f"{version} app-server stdio: output replaced, code and prompt blocked, cleaned")


if __name__ == "__main__":
    main()
