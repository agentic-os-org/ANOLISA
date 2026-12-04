"""Probe the two pinned native reverse RPCs and the cooperative Responses gate."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import tempfile

from test_codex_app_server import Rpc, initialize, start_child, stop_child, trust_hooks
from test_codex_native import direct_catalog, document


def exercise(aw, codex, output, kind, cases):
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="codex-approvals-") as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        cwd, home = root / "work", root / "codex"
        cwd.mkdir(mode=0o700)
        home.mkdir(mode=0o700)
        env = dict(PATH=os.environ["PATH"], HOME=tmp, CODEX_HOME=str(home), TERM="dumb",
                   LOCAL_CODEX_GATEWAY_KEY="fixture-key")
        cfg = document(aw, codex, root / "state", "approval", output)
        spec = cfg["spec"]
        spec["agents"]["codex"]["argv"] = [str(codex), "app-server", "-c", 'model_provider="gateway"']
        spec["events"] = {
            "tool.before": {"enabled": True, "required": True, "approval_timeout_ms": 1800,
                            "steps": [{"id": "scan", "provider": "policy", "operation": "approval",
                                       "effects": ["ask", "observe"], "on_error": "block"}]},
            "permission.request": {"enabled": True, "required": True, "steps": [],
                                   "approval_timeout_ms": 1800},
        }
        if kind == "permission-only":
            del spec["events"]["tool.before"]
        config, descriptor = root / "aw.json", root / "descriptor.json"
        config.write_text(json.dumps(cfg))
        config.chmod(0o600)
        def cli(*args):
            return subprocess.check_output([aw, *args], env=env, cwd=cwd, text=True, timeout=15)

        descriptor.write_text(cli("config", "descriptor", "--config", config, "--agent", "codex",
                                  "--profile", "codex-gateway-approvals"))
        descriptor.chmod(0o600)
        sandbox = "danger-full-access" if kind == "policy" else "read-only"
        policy = "never" if kind == "deny" else "on-request"
        (home / "config.toml").write_text(direct_catalog(home) + f'model="fixture-direct"\n'
            f'approval_policy="{policy}"\nsandbox_mode="{sandbox}"\n'
            '[shell_environment_policy]\ninherit="none"\n[features]\ncode_mode=false\n')
        cli("connect", "--config", config, "--agent", "codex")
        trust_hooks(codex, cwd, env, home, output)
        log = output / "approvals.jsonl"
        log.write_text("")
        argv = ["node", Path(__file__).with_name("codex_approval_worker.mjs"),
                aw, codex, config, descriptor, log]
        worker = start_child(argv, cwd, env, output / "worker.log")
        cleanup.callback(stop_child, worker)
        rpc = Rpc(worker)
        initialize(rpc)
        cleanup.callback(lambda: cli("service", "stop", "--config", config)
                         if (root / "state/aw.sock").exists() else None)
        attached = json.loads(cli("connect", "--config", config, "--sdk-pid", str(worker.pid)))
        Path(str(config) + ".owner").write_text(json.dumps(attached["result"]["handle"]["binding"]["instance_id"]))
        children = {int(pid) for f in Path(f"/proc/{worker.pid}/task").glob("*/children")
                    for pid in f.read_text().split()}
        assert len(children) == 1
        request = 1
        for group in cases:
            threads = []
            for name in group:
                request += 1
                thread = rpc.call(request, "thread/start", {"ephemeral": True})["thread"]["id"]
                threads.append(thread)
                request += 1
                rpc.call(request, "turn/start", {"threadId": thread, "input": [{"type": "text", "text": name}]})
            for name, thread in zip(group, threads):
                rpc.receive(lambda f: f.get("method") == "turn/completed" and f["params"]["threadId"] == thread)
                rows = [json.loads(line) for line in log.read_text().splitlines()]
                row, = [r for r in rows if r.get("thread") == thread and r.get("prompt") == name]
                approvals = [r["request"] for r in rows if r.get("request", {}).get("sessionId") == thread]
                count = 0 if name.endswith(("lossy", "cwd", "-member")) else 1
                assert len(approvals) == count, (name, approvals, row)
                if count == 0:
                    assert row["released"] is False, (name, row)
                for approval in approvals:
                    call = approval["toolCall"]
                    assert call["cwd"] == str(cwd) and call["toolCallId"] == "shared-id"
                    assert approval["event"] == ("tool.before" if kind in ("policy", "deny") else "permission.request")
                    if name.startswith("patch"):
                        assert json.loads(call["rawInputJson"])["command"].startswith("*** Begin Patch")
                    else:
                        assert call["rawInputJson"] == row["raw"] and call["name"] == "Bash", call
                if name.endswith("duplicate-reply"):
                    assert any(r.get("duplicateReply") in ("approval_closed", "approval_unknown")
                               and r["thread"] == thread for r in rows), rows
                marker = cwd / name
                executed = name.endswith(("allow", "duplicate"))
                assert (marker.read_text() if marker.exists() else "") == (
                    ("x\n" if name.startswith("patch") else "x") if executed else ""), (name, row)
                if name.endswith("duplicate"):
                    assert any(r.get("duplicateRefused") and r["thread"] == thread for r in rows)
        worker.stdin.close()
        assert worker.wait(timeout=8) == 0
        assert all(not Path(f"/proc/{pid}").exists() for pid in children)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("aw", "codex", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    assert subprocess.check_output([args.codex, "--version"], text=True).strip() == "codex-cli 0.166.0"
    for kind, groups in {
        "policy": [("policy-pair-allow", "policy-pair-reject"), ("policy-cancel",),
                   ("policy-timeout",), ("policy-lossy",), ("policy-cwd",), ("policy-duplicate",), ("policy-duplicate-reply",)],
        "native": [("cmd-pair-allow", "patch-pair-reject"), ("patch-allow",), ("cmd-reject",),
                   ("cmd-cancel",), ("cmd-timeout",)],
        "permission-only": [("cmd-only-allow",), ("cmd-only-reject",),
                            ("patch-only-allow",), ("patch-only-reject",),
                            ("cmd-plain-member",), ("cmd-escaped-member",)],
        "deny": [("cmd-native-deny",)],
    }.items():
        exercise(args.aw.resolve(), args.codex.resolve(), args.output.resolve() / kind, kind, groups)
        print("passed", kind, flush=True)
    (args.output / "result.json").write_text(json.dumps({
        "version": "codex-cli 0.166.0", "native_command": True, "native_patch": True,
        "gateway_before": True, "duplicate_reply_rejected": True, "concurrent_threads": True,
        "permission_only": True, "duplicate_arguments_rejected": True, "cleaned": True,
    }, indent=2))
