"""Exercise manual /compact in the fixed-policy Qoder TUI on both supported pins."""

import argparse
import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

from reload import AW, interrupted, tui_environment
from native_cleanup import own_children, reap_children
from native_qoder import install

PROVIDER = Path(__file__).resolve().parents[1] / "provider.py"
HOOKS = ("Stop", "PreCompact", "PostCompact")


def configure(root: Path, native: Path, home: Path) -> Path:
    settings = home / ".qoder/settings.json"
    profile = json.loads(settings.read_text())
    hook = {
        "type": "command",
        "command": sys.executable,
        "args": [str(Path(__file__).resolve()), "hook", str(root)],
        "timeout": 10,
    }
    profile["hooks"] = {name: [{"hooks": [hook]}] for name in HOOKS}
    profile["general"] = {"enableAutoUpdate": False}
    settings.write_text(json.dumps(profile))

    argv = [
        str(native),
        "-m",
        "auto",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--max-model-request-retries",
        "0",
        "--max-output-tokens",
        "256",
        "--tools",
        "",
    ]
    providers, capabilities = {}, {}
    for name in ("fault", "record"):
        directory = root / name
        directory.mkdir()
        providers[name] = {
            "protocol": "aw-provider/v1alpha2",
            "transport": {
                "type": "stdio",
                "location": "agent",
                "argv": [sys.executable, str(PROVIDER), str(directory)],
            },
            "config": {"fail_compact": name == "fault"},
            "timeout_ms": 2000,
            "max_output_bytes": 4096,
        }
        capabilities[name] = {
            "apiVersion": "aw-provider-capabilities/v1alpha1",
            "version": "1",
            "capabilities": {
                "save_context": {
                    "modes": ["best_effort"],
                    "tool_class": "all",
                    "bindings": [
                        {
                            "id": "before",
                            "event": "compact.before",
                            "operation": "compact",
                            "effects": ["observe"],
                        }
                    ],
                }
            },
        }
    document = {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": "qoder-compact"},
        "spec": {
            "daemon": {
                "startup": "on_demand",
                "endpoint": "auto",
                "state_dir": str(root / "state"),
            },
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"qoder": {"adapter": "qoder", "argv": argv}},
            "providers": providers,
            "events": {},
        },
    }
    deployment = root / "aw.deployment.json"
    deployment.write_text(
        json.dumps(
            {
                "apiVersion": "aw-deployment/v1alpha1",
                "configuration": document,
                "capabilities": capabilities,
            }
        )
    )
    config = root / "aw.json"
    config.write_text(
        json.dumps(
            {
                "apiVersion": "aw/v1alpha2",
                "providers": {
                    name: {"save_context": "best_effort"} for name in providers
                },
            }
        )
    )
    deployment.chmod(0o600)
    config.chmod(0o600)
    return config


def drive(master: int, root: Path) -> None:
    deadline = time.monotonic() + 120
    screen = b""
    stage = "prompt"
    log = root / "native.jsonl"
    while time.monotonic() < deadline:
        if select.select([master], [], [], 0.1)[0]:
            chunk = os.read(master, 65536)
            if b"\x1b[6n" in chunk:
                os.write(master, b"\x1b[1;1R")
            if stage == "prompt":
                screen = (screen + chunk)[-65536:]
                plain = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", screen)
                if b"forshortcuts" in b"".join(plain.lower().split()):
                    os.write(master, b"Reply with the word ready only.")
                    time.sleep(0.5)
                    os.write(master, b"\r")
                    stage = "Stop"
        if stage == "Stop" and log.exists() and '"Stop"' in log.read_text():
            # Let the completed reply return control to the TUI input editor.
            time.sleep(0.6)
            os.write(master, b"/compact")
            time.sleep(0.6)
            os.write(master, b"\r")
            stage = "PostCompact"
        if stage == "PostCompact" and '"PostCompact"' in log.read_text():
            return
    raise TimeoutError(f"Qoder TUI did not reach {stage}")


def validate(root: Path) -> dict:
    rows = [
        json.loads(line) for line in (root / "native.jsonl").read_text().splitlines()
    ]
    assert tuple(row["name"] for row in rows) == HOOKS
    session = rows[0]["session"]
    assert session and all(row["session"] == session for row in rows)
    assert all(row["trigger"] == "manual" for row in rows[1:])
    events = []
    for name in ("fault", "record"):
        requests = [
            json.loads(path.read_text())["request"]
            for path in (root / name).glob("*.call.json")
        ]
        [request] = [item for item in requests if item["method"] == "invoke"]
        assert request["identity"]["session"]["native_session_id"] == session
        events.append(request["event"])
    event = events[0]
    assert event == events[1] and event["session_id"] == session
    assert event["name"] == "compact.before" and event["native"] == {}
    assert set(event) == {"name", "agent", "native", "cwd", "session_id", "compaction"}
    assert event["compaction"]["id"] and event["compaction"]["trigger"] == "manual"
    return {
        "deliveries": len(events),
        "trigger": event["compaction"]["trigger"],
        "shared_attempt": True,
        "native_hooks": [row["name"] for row in rows],
    }


def exercise(aw: Path, native: Path, token: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="aw-qc-") as directory:
        root = Path(directory)
        env = tui_environment(root)
        version = subprocess.check_output(
            [native, "--version"], env=env, text=True, timeout=10
        ).strip()
        config = configure(root, native, Path(env["HOME"]))
        master, slave = pty.openpty()
        process = None
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
            process = subprocess.Popen(
                [aw, "run", "--config", config, "--agent", "qoder"],
                env={**env, "QODER_PERSONAL_ACCESS_TOKEN": token},
                cwd=root,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
            )
            os.close(slave)
            slave = None
            drive(master, root)
        finally:
            if slave is not None:
                os.close(slave)
            os.close(master)
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                    raise
            if (root / "state/aw.sock").exists():
                subprocess.run(
                    [aw, "service", "stop", "--config", config],
                    env=env,
                    cwd=root,
                    capture_output=True,
                    check=True,
                    timeout=10,
                )
        summary = validate(root)
    return {"native_version": version, "runtime_removed": not root.exists(), **summary}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--agent-bin", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    token = os.environ.pop("QODER_PERSONAL_ACCESS_TOKEN", "")
    if not token:
        raise RuntimeError("Qoder TUI acceptance requires QODER_PERSONAL_ACCESS_TOKEN")
    args.output.mkdir(parents=True, exist_ok=True)
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, interrupted)
    aw = args.bin.resolve() / "aw"
    pin = json.loads((AW / "tests/native-matrix.json").read_text())["agents"]["qoder"][
        "qoder_compact_cli"
    ]
    own_children()
    try:
        with tempfile.TemporaryDirectory(prefix="aw-qoder-pin-") as directory:
            target = Path(directory) / "qoder"
            installed = install(pin, target)
            (args.output / "native-install.json").write_text(
                json.dumps(installed, indent=2) + "\n"
            )
            cases = [
                exercise(aw, native, token)
                for native in (args.agent_bin.resolve(), target / "qodercli")
            ]
    finally:
        reaped = reap_children()
        (args.output / "cleanup.json").write_text(
            json.dumps({"passed": True, "reaped": reaped}) + "\n"
        )
    (args.output / "results.json").write_text(
        json.dumps({"cases": cases}, indent=2) + "\n"
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["hook"]:
        # Omit the prompt, reply, transcript path and native summary.
        data = json.load(sys.stdin)
        record = {
            "name": data["hook_event_name"],
            "session": data["session_id"],
            "trigger": data.get("trigger"),
        }
        with (Path(sys.argv[2]) / "native.jsonl").open("a") as stream:
            stream.write(json.dumps(record) + "\n")
    else:
        main()
