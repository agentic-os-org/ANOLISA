"""Exercise legacy strict Post cases or six real-Provider short-policy scenarios."""

import argparse
import hashlib
import time
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sec_core"))
from runtime import Backend, Processes, await_condition, checked, save

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from short_policy import digest, write

sys.path.insert(0, str(Path(__file__).resolve().parents[5] / "scripts"))
from native_cleanup import own_children, reap_children

SHORT_CASES = [
    "shell_allowed",
    "shell_denied",
    "shell_required_failure",
    "shell_changed_after_check",
    "compression_adopted",
    "compression_recoverable_failure",
]
CAPABILITIES = {
    "shell_scan": {"provider": "security", "version": "0.3.0"},
    "tool_output_compression": {"provider": "tokenless", "version": "0.3.0"},
}
PROVIDER_VERSIONS = {
    "sec-core": CAPABILITIES["shell_scan"]["version"],
    "tokenless": CAPABILITIES["tool_output_compression"]["version"],
}
SEC_IMAGE = "ubuntu:24.04@sha256:68ee22004a9109b44973313b02ff7b1de250f1de0f5ecb628d73f579aaff33ac"

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--aw", type=Path, required=True)
parser.add_argument("--npm", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
parser.add_argument("--expected-target", choices=["linux-x64", "linux-arm64"])
parser.add_argument("--short-policy", action="store_true")
parser.add_argument("--sdk-pid", action="store_true",
                    help="attach the installed @anolisa/aw-sdk-qoder public Hooks to the short-policy worker")
parser.add_argument("--case", choices=["allow", "failure", "timeout", "report", "native-error", "failure-error", "replace", "late-mutation", "gate-safe", "gate-late", "gate-timeout", "gate-error", "gate-native-error", *SHORT_CASES])
args = parser.parse_args()
args.bin = args.aw.resolve().parent
if args.sdk_pid and not args.short_policy:
    parser.error("--sdk-pid requires --short-policy")
if args.case in SHORT_CASES and not args.short_policy:
    parser.error("this case requires --short-policy")
if args.short_policy and args.case and args.case not in SHORT_CASES:
    parser.error("the selected legacy Post case is incompatible with --short-policy")
own_children()
fixture = Path(__file__).resolve().parent
evidence = args.output.resolve()
evidence.mkdir(parents=True, exist_ok=False)
sdk = args.npm.resolve() / "node_modules/@qoder-ai/qoder-agent-sdk"
metadata = json.loads((sdk / "package.json").read_text())
workers = {"1.0.55": "1.1.75", "1.0.56": "1.1.78", "1.0.57": "1.1.81"}
assert workers.get(metadata["version"]) == metadata["qoderCliVersion"]
if args.short_policy:
    assert metadata["version"] == "1.0.56" and metadata["qoderCliVersion"] == "1.1.78"
worker = sdk / "dist/_worker/qoder-worker-runtime.obf.mjs"
reported_worker = subprocess.check_output(["node", str(worker), "--version"], text=True, timeout=15).strip()
assert reported_worker == metadata["qoderCliVersion"]
assert os.environ.get("QODER_PERSONAL_ACCESS_TOKEN"), "native Post acceptance requires a PAT"
target = subprocess.check_output(["node", "-p", "process.platform+'-'+process.arch"], text=True, timeout=10).strip()
if args.expected_target:
    assert target == args.expected_target, f"expected {args.expected_target}, got {target}"
fingerprint = lambda: {name: hashlib.sha256((sdk / name).read_bytes()).hexdigest()
                       for name in ["dist/index.js", "dist/_worker/qoder-worker-runtime.obf.mjs"]}
original = fingerprint()
results = []


def short_configuration(case, argv, socket, wrapper):
    """Bind the selected resident Worker to the current real Providers."""
    document = {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": "qoder-short-policy"},
        "spec": {
            "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(case / "state")},
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"sdk": {
                "adapter": "qoder-sdk",
                "argv": argv,
                # This verified native settings path rejects application input rewrites.
                "qoder_sdk": {"declarative_plugins": True},
            }},
            "providers": {
                "security": {
                    "protocol": "aw-provider/v1alpha2",
                    "transport": {"type": "stdio", "location": "agent", "argv": [
                        str(args.bin / "aw-provider-sec-core"), "--cli",
                        str(args.bin / "agent-sec-cli"), "--socket", str(socket),
                    ]},
                    "timeout_ms": 2000,
                    "max_output_bytes": 4096,
                    "config": {"version": 1},
                },
                "tokenless": {
                    "protocol": "aw-provider/v1alpha2",
                    "transport": {"type": "stdio", "location": "agent", "argv": [
                        str(args.bin / "aw-provider-tokenless"), "--cli", str(wrapper),
                        "--data-dir", str(case / "state/tokenless"),
                    ]},
                    "timeout_ms": 2000,
                    "max_output_bytes": 1048576,
                    "config": {"version": 1},
                },
            },
            "events": {},
        },
    }
    return write(document, case, CAPABILITIES)


for mode in [args.case] if args.case else (SHORT_CASES if args.short_policy else ["allow", "failure", "timeout", "report", "native-error", "failure-error", "replace", "late-mutation"]):
    started = time.monotonic()
    output = evidence / mode
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="post-", dir=evidence.parent) as temporary:
        case = Path(temporary)
        (case / "work").mkdir()
        (case / "home").mkdir()
        (case / "work/node_modules").symlink_to(args.npm.resolve() / "node_modules", target_is_directory=True)
        shutil.copyfile(fixture / "post-native.mjs", case / "work/app.mjs")
        shutil.copyfile(fixture / "post-evidence.mjs", case / "work/post-evidence.mjs")
        environment = {**os.environ, "HOME": str(case / "home"), "QODER_CONFIG_DIR": str(case / "home/.qoder"),
                       "QODER_TEST_ROOT": str(case), "QODER_POST_CASE": mode, "XDG_RUNTIME_DIR": str(case),
                       "QODER_TEST_SDK_VERSION": metadata["version"],
                       "QODER_TEST_WORKER_VERSION": metadata["qoderCliVersion"]}
        argv = [shutil.which("node"), str(case / "work/app.mjs")]
        processes = Processes(case, output, environment)
        backend = Backend(case, output, processes, args.bin, SEC_IMAGE) if args.short_policy else None
        if args.short_policy:
            first = case / "work/first-tool"
            producer = (
                "import json,pathlib; "
                f"p=pathlib.Path({str(first)!r}); p.open('a').write('run\\n'); "
                "print(json.dumps({'values':list(range(100)),'unicode':'你好',"
                "'message':'AW_NATIVE_POST_RESULT'},indent=2,ensure_ascii=False))"
            )
            # Keep nested shell quoting out of the hosted model's tool arguments.
            script = case / "work/produce.py"
            script.write_text(producer)
            safe_command = "python3 " + shlex.quote(str(script))
            owned = case / "work/delete-fixture"
            owned.mkdir()
            (owned / "sentinel").write_text("preserve on denial\n")
            risk_command = "rm -rf " + shlex.quote(str(owned)) + " && " + safe_command
            command = risk_command if mode == "shell_denied" else safe_command
            environment.update(
                QODER_SHORT_POLICY="1",
                QODER_TOOL_COMMAND=command,
                QODER_REWRITE_COMMAND="printf changed > " + shlex.quote(str(case / "work/changed-tool")),
                QODER_SHORT_POLICY_DIGEST=digest(),
                QODER_PROVIDER_VERSIONS=json.dumps(PROVIDER_VERSIONS),
                TOKENLESS_STATS_ENABLED="0",
                TOKENLESS_SLS_ENABLED="0",
                AW_TEST_TOKENLESS_CLI=str(args.bin / "tokenless"),
                AW_TEST_TOKENLESS_LOG=str(case / "tokenless.jsonl"),
                AW_TEST_TOKENLESS_FAILURE="1" if mode == "compression_recoverable_failure" else "0",
            )
            wrapper = case / "tokenless-cli"
            shutil.copyfile(fixture.parent / "sec_core/tokenless.py", wrapper)
            wrapper.chmod(0o700)
            config = short_configuration(case, argv, backend.socket, wrapper)
            validated = json.loads(checked(
                [args.aw, "config", "validate", "--config", config, "--json"], env=environment
            ).stdout)["result"]
            assert validated["policy_source_sha256"] == digest()
            assert validated["provider_versions"] == PROVIDER_VERSIONS
            save(output / "validation.json", validated)
        else:
            config = case / "aw.json"
            save(config, {"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration", "metadata": {"name": "qoder-post"},
                 "spec": {"daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(case / "state")},
                          "execution": {"guarantee": "native_hook", "default_event_budget_ms": 2000},
                          "audit": {"enabled": True, "payload": "metadata_only"},
                          "agents": {"sdk": {"adapter": "qoder-sdk", "argv": argv}},
                          "providers": {"policy": {"protocol": "aw-provider/v1alpha2", "config": {}, "timeout_ms": 1000,
                              "max_output_bytes": 1024, "transport": {"type": "stdio", "location": "agent",
                              "argv": [sys.executable, str(fixture / "post-policy.py")]}}},
                          "events": {event: {"enabled": True, "steps": [{"id": label, "provider": "policy",
                                     "operation": "check", "effects": ["observe"], "on_error": action}]}
                                     for event, label, action in [("tool.before", "before", "block"),
                                     ("tool.after", "after", "report" if mode == "report" else "withhold_result")]}}})
            if mode.startswith("gate-"):
                document = json.loads(config.read_text())
                document["spec"]["events"]["tool.after"]["steps"][0]["on_error"] = "report"
                document["spec"]["events"]["security.violation"] = {"enabled": True, "required": True,
                    "steps": [{"id": "final", "provider": "policy", "operation": "check",
                               "effects": ["observe", "block"], "on_error": "block"}]}
                save(config, document)
            if mode == "replace":
                document = json.loads(config.read_text())
                document["spec"]["events"]["tool.after"]["steps"][0]["effects"] = ["observe", "replace_result"]
                save(config, document)
        try:
            if backend is not None:
                backend.start()
                direct = backend.scan(command, timeout_ms=4000)
                save(output / "direct-scan.json", direct)
                verdict = json.loads(direct["stdout"])
                assert direct["exit_code"] == 0 and verdict["ok"] is True
                assert verdict["verdict"] == ("warn" if mode == "shell_denied" else "pass")
                if mode == "shell_required_failure":
                    backend.inject("backend-error")
                    probe = json.loads((output / "fault-probe.json").read_text())
                    assert probe["exit_code"] != 0
            processes.start("service", [str(args.aw.resolve()), "service", "serve", "--config", str(config), "--state-dir", str(case / "state")])
            await_condition(lambda: (case / "state/aw.sock").exists(), 10, "AW service readiness")
            if args.sdk_pid:
                descriptor = case / "descriptor.json"
                compiled = checked([args.aw, "config", "descriptor", "--config", config, "--agent", "sdk",
                                    "--profile", "qoder-public-hooks", "--write-config", case / "effective.json"],
                                   env=environment)
                descriptor.write_text(compiled.stdout)
                descriptor.chmod(0o400)
                run = processes.start("worker", argv, extra_env={
                    "QODER_TEST_DESCRIPTOR": str(descriptor), "QODER_TEST_AW": str(args.aw.resolve())})
                attached = checked([args.aw, "connect", "--config", config, "--sdk-pid", str(run.pid),
                                    "--timeout-ms", "12000"], env=environment, timeout=20)
                save(output / "attach.json", json.loads(attached.stdout))
                (case / "attached").touch()
            else:
                run = processes.start("worker", [str(args.aw.resolve()), "run", "--config", str(config), "--agent", "sdk"])
            for _, _, record in processes.items:
                record["deadline_seconds"] = 120
            processes.record()
            assert processes.wait(run, 110) == 0, f"{mode} failed; inspect worker.log"
            status = json.loads(subprocess.check_output([str(args.aw.resolve()), "service", "status", "--config", str(config)],
                                cwd=case / "work", env=environment, text=True, timeout=10))
            assert status["result"]["bindings"] == 0 and status["result"]["events"] == 0
            save(output / "status.json", status)
            results.append(json.loads((case / "results.json").read_text()))
        finally:
            for name in ("events.jsonl", "daemon-process.json", "results.json", "native-messages.json",
                         "native-stderr.log", "tokenless.jsonl", "aw.yaml", "aw.deployment.json"):
                if (case / name).exists():
                    shutil.copyfile(case / name, output / name)
            try:
                if backend is not None:
                    backend.close()
            finally:
                processes.close()
            reaped = reap_children()
            pids = json.loads((case / "daemon-process.json").read_text())["pids"] if (case / "daemon-process.json").exists() else []
            assert all(not Path(f"/proc/{pid}").exists() for pid in pids)
            for log in output.iterdir():
                if log.is_file():
                    log.write_text(log.read_text(errors="replace").replace(environment["QODER_PERSONAL_ACCESS_TOKEN"], "[REDACTED]"))
            save(output / "cleanup.json", {"daemon_pids_absent": pids, "reaped": reaped,
                 "processes_stopped": all(item[2].get("pid_absent") for item in processes.items),
                 "backend_removed": backend.record.get("removed", True) if backend is not None else True})
    assert not case.exists()
    assert fingerprint() == original, "native installed files changed"
    results[-1].update(target=target, source_sha256=original, package_unchanged=True,
                       elapsed_ms=round((time.monotonic() - started) * 1000))
save(evidence / "results.json", results)
