"""Exercise the installed AW CLI/SDK without a scanner or a daemon socket."""

import asyncio
import json
import os
from pathlib import Path
import subprocess

from aw_sdk import Instance


async def exercise():
    endpoint = Path("state/io.sock").resolve()
    instance = Instance(
        endpoint=str(endpoint),
        target="app",
        availability="required",
        capabilities={
            "adapter": "sdk",
            "version": "aw-hook-source/v1",
            "entrypoint": "application",
            "events": {"session.start": ["observe"], "session.end": ["observe"]},
        },
        install=lambda routes: True,
    )
    try:
        while not endpoint.exists():
            await asyncio.sleep(0.01)
        assert await instance.connect()
        async with await instance.task() as task:
            await task.emit("session.start", {"session_id": "native"})
            key = task.connection["handle"]["binding"]["instance_id"] + "\0native"
            assert json.loads(Path("registry").read_text())["sessions"][key]["active"]
            await task.emit(
                "session.end", {"session_id": "native", "reason": "completed"}
            )
    finally:
        await instance.close()


if __name__ == "__main__":
    service = subprocess.Popen(
        [
            os.environ["AW_TEST_BINARY"],
            "service",
            "serve",
            "--config",
            str(Path("aw.json").resolve()),
            "--state-dir",
            str(Path("state").resolve()),
        ]
    )
    try:
        asyncio.run(asyncio.wait_for(exercise(), 10))
    finally:
        service.terminate()
        try:
            service.wait(3)
        except subprocess.TimeoutExpired:
            service.kill()
            service.wait(3)
