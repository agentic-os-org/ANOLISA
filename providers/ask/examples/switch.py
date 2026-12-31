"""Exercise a live approval switch against a simulated tool. No shell is run."""

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from aw_sdk.sources import LanguageSource, SourceDenied

HERE = Path(__file__).resolve().parent
OFF = "apiVersion: aw/v1alpha2\nproviders: {}\n"
ON = "apiVersion: aw/v1alpha2\nproviders:\n  ask:\n    shell_approval: enforce\n"


def deployment(state: Path, provider: Path) -> dict:
    """Bind the executable and the application's shell mapping once at startup."""
    return {
        "apiVersion": "aw-deployment/v1alpha1",
        "configuration": {
            "apiVersion": "aw/v1alpha1",
            "kind": "AWConfiguration",
            "metadata": {"name": "demo"},
            "spec": {
                "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(state)},
                "execution": {"guarantee": "native_hook", "default_event_budget_ms": 4000},
                "audit": {"enabled": True, "payload": "metadata_only"},
                "agents": {"app": {"adapter": "sdk", "argv": [sys.executable, __file__]}},
                "providers": {
                    "ask": {
                        "protocol": "aw-provider/v1alpha2",
                        "transport": {
                            "type": "stdio",
                            "location": "agent",
                            "argv": [str(provider)],
                        },
                        "timeout_ms": 2000,
                        "max_output_bytes": 65536,
                        "config": {},
                    }
                },
                "events": {},
            },
        },
        "capabilities": {"ask": json.loads((HERE.parent / "capabilities.json").read_text())},
        "targets": {
            "app": {
                "shell_tools": [
                    {
                        "native_name": "run_shell",
                        "provider_name": "run_shell",
                        "input_pointer": "/command",
                    }
                ]
            }
        },
    }


async def demo(aw: Path, state: Path, policy: Path) -> None:
    endpoint = str(state / "io.sock")
    management = state / "aw.sock"
    prompts = []
    busy = False

    def update(candidate: str, expected_error: str | None = None) -> None:
        policy.write_text(candidate)
        result = subprocess.run(
            [aw, "update", "--socket", management, "--agent", "app", "--policy", policy],
            capture_output=True, text=True, timeout=8,
        )
        if expected_error:
            assert result.returncode and expected_error in result.stderr, result.stderr
        else:
            result.check_returncode()

    async def present(request: dict, cancelled: asyncio.Event) -> str:
        nonlocal busy
        call = request["toolCall"]
        prompts.append(call["toolCallId"])
        # Scripted decisions for this demo only. A real application shows the
        # exact input to its operator and observes the cancellation signal.
        if len(prompts) == 1:
            await asyncio.to_thread(update, OFF, "busy")
            busy = True
            return "reject_once"
        return "cancelled" if cancelled.is_set() else "allow_once"

    async with LanguageSource.create(endpoint=endpoint, target="app", reloadable=True):
        await asyncio.to_thread(update, ON, "unsupported")
    async with LanguageSource.create(
        endpoint=endpoint, target="app", reloadable=True, on_approval_requested=present
    ) as source:
        async def check(name: str, expected: str, tool: str = "run_shell") -> None:
            async with source.session(name) as session:
                if name == "reject":
                    await asyncio.to_thread(update, OFF, "busy")
                try:
                    _, _, result = await session.before_tool(
                        tool, {"command": "pwd"}, call_id=name
                    )
                    outcome = result["coverage"]
                except SourceDenied:
                    outcome = "denied"
                print(name, outcome)
                assert outcome == expected, (name, outcome)

        await check("initial", "not_configured")
        await asyncio.to_thread(update, ON)
        await check("unrelated", "checked", tool="read")
        await check("reject", "denied")
        assert busy
        await check("allow", "checked")
        await asyncio.to_thread(update, OFF)
        await check("off", "not_configured")
        assert prompts == ["reject", "allow"]


def run(aw: Path, provider: Path) -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        state = root / "state"
        state.mkdir(mode=0o700)
        policy = root / "aw.yaml"
        policy.write_text(OFF)
        binding = root / "aw.deployment.json"
        binding.write_text(json.dumps(deployment(state, provider)))
        for path in (policy, binding):
            path.chmod(0o600)
        service = subprocess.Popen(
            [aw, "service", "serve", "--config", policy, "--state-dir", state]
        )
        try:
            for _ in range(250):
                if (state / "io.sock").exists() or service.poll() is not None:
                    break
                time.sleep(0.02)
            asyncio.run(asyncio.wait_for(demo(aw, state, policy), timeout=30))
        finally:
            service.terminate()
            service.wait(timeout=5)


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]).resolve(strict=True))
