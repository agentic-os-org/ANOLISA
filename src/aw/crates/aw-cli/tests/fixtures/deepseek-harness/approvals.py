"""Exercise presenter-equipped Bash sessions and the unattended admission boundary."""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


FIXTURE = Path(__file__).resolve().parent
AW = FIXTURE.parents[4]
DUPLICATES = ["duplicate-literal", "duplicate-escaped"]
CASES = {
    "both": [
        "allow",
        "reject",
        "cancel",
        "before-reject",
        "native-deny",
        "policy-only",
        "cwd-change",
        "dispatch-change",
        "observer-failure",
        "rounded",
        *DUPLICATES,
        "timeout",
        "abort",
        "disconnect",
    ],
    "permission-only": ["allow", "reject", "native-deny", *DUPLICATES],
    "before-only": ["policy-only", "before-reject", "native-deny", *DUPLICATES],
}


def configuration(root: Path, dsh: Path) -> dict:
    return {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": "approval"},
        "spec": {
            "daemon": {
                "startup": "on_demand",
                "endpoint": "auto",
                "state_dir": str(root / "state"),
            },
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 4000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {
                "dsh": {
                    "adapter": "deepseek-harness",
                    "argv": [str(dsh), "--profile", "headless"],
                }
            },
            "providers": {
                "p": {
                    "protocol": "aw-provider/v1alpha1",
                    "transport": {
                        "type": "stdio",
                        "location": "agent",
                        "argv": [
                            sys.executable,
                            str(FIXTURE / "policy.py"),
                            str(root),
                            "approval",
                        ],
                    },
                    "timeout_ms": 2000,
                    "max_output_bytes": 65536,
                    "config": {},
                }
            },
            "events": {
                "tool.before": {
                    "enabled": True,
                    "required": True,
                    "approval_timeout_ms": 8000,
                    "steps": [
                        {
                            "id": "confirm",
                            "match": {"tools": ["bash"]},
                            "provider": "p",
                            "operation": "confirm",
                            "effects": ["ask"],
                            "on_error": "block",
                        }
                    ],
                },
                "permission.request": {
                    "enabled": True,
                    "required": True,
                    "match": {"tools": ["native:deepseek-harness:bash"]},
                    "approval_timeout_ms": 2500,
                    "steps": [],
                },
            },
        },
    }


def run(root: Path, mode: str, policy: str, aw: Path, npm: Path, output: Path) -> list:
    dsh = npm / "node_modules/.bin/dsh"
    config = root / "aw.json"
    document = configuration(root, dsh)
    events = document["spec"]["events"]
    if policy == "permission-only":
        del events["tool.before"]
    elif policy == "before-only":
        del events["permission.request"]
    else:
        for event in events.values():
            event["steps"].insert(0, {
                "id": "observer", "provider": "p", "operation": "observe",
                "effects": ["observe"], "on_error": "report",
            })
    label = mode if policy == "both" else f"{mode}-{policy}"
    config.write_text(json.dumps(document))
    config.chmod(0o600)

    def command(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [aw, *args], cwd=root, capture_output=True, text=True, timeout=20
        )

    patch = root / "patch.json"
    patch.write_text(
        json.dumps(
            [
                # The presenting application drives its own sessions instead of the CLI runner.
                *(
                    [{"id": "headless-runner", "disabled": True}]
                    if mode == "cordis"
                    else []
                ),
                {"id": "llm-deepseek", "disabled": True},
                {"id": "session-title-llm", "disabled": True},
                {
                    "insert": [
                        {
                            "id": "approval-fixture",
                            "name": (FIXTURE / "approval-app.mjs").as_uri(),
                        }
                    ]
                },
            ]
        )
    )
    env = {
        **os.environ,
        "AW_TEST_BINARY": str(aw),
        "AW_DSH_MODE": mode,
        "AW_DSH_CASES": json.dumps(CASES[policy]),
        "AW_DSH_LABEL": label,
        "AW_DSH_NPM": str(npm),
        "HOME": str(root),
        "DSH_HOME": str(root / "home"),
        "DSH_AGENTS_HOME": str(root / "agents"),
        "DSH_TELEMETRY_DISABLED": "1",
        "NODE_OPTIONS": "--import="
        + (
            AW / "crates/aw-adapter/native/deepseek-harness/result-preload.mjs"
        ).as_uri(),
    }
    try:
        if mode == "cordis":
            for argv in (
                [
                    "config",
                    "descriptor",
                    "--agent",
                    "dsh",
                    "--profile",
                    "deepseek-cordis-hooks",
                ],
                ["run", "--agent", "dsh"],
            ):
                denied = command(*argv, "--config", str(config))
                reason = (
                    "requested effect is not supported"
                    if policy == "before-only"
                    else "Adapter evidence lacks"
                )
                assert denied.returncode != 0 and reason in denied.stderr, denied
        if mode == "cordis" and policy == "both":
            for route in (events["tool.before"]["steps"][-1], events["permission.request"]):
                tools = route["match"]["tools"]
                tools.append("native:deepseek-harness:read")
                config.write_text(json.dumps(document))
                denied = command("config", "descriptor", "--config", str(config), "--agent",
                                 "dsh", "--profile", "deepseek-cordis-approvals")
                assert denied.returncode and "approval must select only bash" in denied.stderr
                tools.pop()
            config.write_text(json.dumps(document))
        descriptor = command(
            "config",
            "descriptor",
            "--config",
            str(config),
            "--agent",
            "dsh",
            "--profile",
            "deepseek-cordis-approvals",
        )
        assert descriptor.returncode == 0, descriptor.stderr
        (root / "descriptor.json").write_text(descriptor.stdout)
        (root / "descriptor.json").chmod(0o600)
        with (
            (output / f"{label}.log").open("w") as log,
            subprocess.Popen(
                [
                    dsh,
                    "--profile",
                    "acp" if mode == "acp" else "headless",
                    "--patch",
                    patch,
                ],
                env=env,
                cwd=root,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=log,
                start_new_session=True,
            ) as child,
        ):
            try:
                deadline = time.monotonic() + 65
                while (
                    child.poll() is None
                    and not (root / "complete").exists()
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.05)
                assert (root / "complete").exists(), (
                    f"{mode} fixture did not finish; see {log.name}"
                )
                assert (root / "complete").read_text() == "ok", (
                    root / "complete"
                ).read_text()
            finally:
                child.stdin.close()
                try:
                    child.wait(5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(5)

        def rows(name: str) -> list:
            data = (root / name).read_text()
            (output / f"{label}-{name}").write_text(data)
            return [json.loads(line) for line in data.splitlines()]

        status = json.loads(
            command("service", "status", "--config", str(config)).stdout
        )["result"]
        assert (
            status["bindings"],
            status["events"],
            status["resources"]["usage"]["invocations"],
        ) == (0, 0, 0), status
        (output / f"{label}-status.json").write_text(json.dumps(status))
        rows("prompts.jsonl")
        if policy == "both":
            assert rows("faults.jsonl") == ["tool.before", "permission.request"]
            withdrawn = {entry["id"]: entry["ms"] for entry in rows("withdrawn.jsonl")}
            assert set(withdrawn) == {"abort", "disconnect", "timeout"}, withdrawn
            assert max(withdrawn["abort"], withdrawn["disconnect"]) < 2000, withdrawn
        markers = {
            str(p.relative_to(root)): p.read_text() for p in root.rglob("marker-*")
        }
        assert markers == {
            f"marker-{case}": "x"
            for case in CASES[policy]
            if case in {"allow", "policy-only", "observer-failure"}
        }, markers
        passed = rows("passed.jsonl")
        assert {entry["case"] for entry in passed} == {
            f"{label}-{case}" for case in CASES[policy]
        }
        return passed
    finally:
        if (root / "state/aw.sock").exists():
            stopped = command("service", "stop", "--config", str(config))
            assert stopped.returncode == 0, stopped.stderr


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("bin", "npm", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    npm = args.npm.resolve()
    for package, version in [
        ("@deepseek-ai/dsh", "0.2.1-rc.5"),
        ("@agentclientprotocol/sdk", "1.4.0"),
    ]:
        assert (
            json.loads((npm / "node_modules" / package / "package.json").read_text())[
                "version"
            ]
            == version
        )
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    passed = []
    for mode in ("acp", "cordis"):
        for policy in CASES:
            with tempfile.TemporaryDirectory(prefix="aw-dsh-") as td:
                passed.extend(
                    run(Path(td), mode, policy, args.bin.resolve() / "aw", npm, output)
                )
    (output / "results.json").write_text(json.dumps(passed, indent=2) + "\n")


if __name__ == "__main__":
    main()
