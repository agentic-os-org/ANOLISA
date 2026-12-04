"""Run a framework-free compaction through the AW service and Python SDK."""

import argparse
import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from aw_sdk.sources import LanguageSource

HERE = Path(__file__).resolve().parent


def configure(root: Path, output: Path, share: bool) -> Path:
    manifest = json.loads((HERE / "capabilities.json").read_text())
    provider = {
        "protocol": "aw-provider/v1alpha2",
        "transport": {
            "type": "stdio",
            "location": "agent",
            "argv": [sys.executable, str(HERE / "provider.py")],
        },
        "timeout_ms": 2000,
        "max_output_bytes": 4096,
        "config": {"path": str(output)},
    }
    if share:
        provider["include_compaction_context"] = True
    spec = {
        "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(root)},
        "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
        "audit": {"enabled": True, "payload": "metadata_only"},
        "agents": {"app": {"adapter": "sdk", "argv": [sys.executable]}},
        "providers": {"compress2file": provider},
        "events": {},
    }
    binding = {
        "apiVersion": "aw-deployment/v1alpha1",
        "capabilities": {"compress2file": manifest},
        "configuration": {
            "apiVersion": "aw/v1alpha1",
            "kind": "AWConfiguration",
            "metadata": {"name": "compress2file"},
            "spec": spec,
        },
    }
    policy = root / "aw.yaml"
    policy.write_bytes((HERE / "aw.yaml").read_bytes())
    deployment = root / "aw.deployment.json"
    deployment.write_text(json.dumps(binding))
    for path in (policy, deployment):
        path.chmod(0o600)
    return policy


async def compact(endpoint: Path, share: bool, operation_id: str) -> None:
    source = LanguageSource.create(
        endpoint=str(endpoint), target="app", events=["compact.before"], timeout_ms=5000
    )
    history = [{"role": "user", "content": "Keep the blue notebook."}]
    try:
        await source.connect()
        async with source.session("example") as session:
            await session.compact_before(
                "manual",
                operation_id=operation_id,
                context_revision="history-1",
                context={"scope": "history", "messages": history} if share else None,
            )
            history[:] = [{"role": "assistant", "content": "Summary: blue notebook"}]
    finally:
        await source.close()


def check_archive(path: Path, operation_id: str, offset: int) -> None:
    # A best-effort observer can fail while the application completes normally.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                stream.seek(offset)
                for line in stream:
                    if json.loads(line)["compaction"]["id"] == operation_id:
                        return
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(f"Cannot verify the archive at {path}: {error}") from error
    raise SystemExit(f"No entry for {operation_id} in {path}. Check the directory and file permissions.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--aw", default="aw")
    parser.add_argument("--include-context", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="aw-c2f-") as directory:
        root = Path(directory) / "state"
        root.mkdir(mode=0o700)
        policy = configure(root, args.output.absolute(), args.include_context)
        endpoint = root / "aw.sock"
        service = subprocess.Popen(
            [args.aw, "service", "serve", "--config", str(policy), "--state-dir", str(root)]
        )
        try:
            deadline = time.monotonic() + 10
            while not endpoint.exists():
                if service.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("AW service failed to start")
                time.sleep(0.02)
            operation_id = str(uuid4())
            offset = args.output.lstat().st_size if args.output.exists() else 0
            asyncio.run(compact(endpoint, args.include_context, operation_id))
            check_archive(args.output, operation_id, offset)
        finally:
            service.terminate()
            try:
                service.wait(timeout=5)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait()


if __name__ == "__main__":
    main()
