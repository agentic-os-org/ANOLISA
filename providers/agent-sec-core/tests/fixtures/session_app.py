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
            "events": {
                "session.start": ["observe"],
                "tool.before": ["observe", "block"],
                "session.end": ["observe"],
            },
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
            dispatched = []
            for call, name, payload, label in [
                ("1", "read", {"path": "notes"}, "notes"),
                ("2", "read", {"path": "../other/notes"}, "escape-path"),
                ("3", "bash", {"command": 'wc -c "John\'s notes"'}, "wc-c"),
                ("4", "bash", {"command": 'grep -c "don\'t" notes'}, "grep-c"),
                ("5", "bash", {"command": "wc -c /etc/passwd"}, "wc-escape"),
                ("6", "bash", {"command": 'bash -c "cat /etc/passwd"'}, "bash-c-escape"),
            ]:
                decision = await task.emit(
                    "tool.before",
                    {
                        "session_id": "native",
                        "call_id": call,
                        "name": name,
                        "input": payload,
                    },
                )
                assert decision["coverage"] == "checked", decision
                if decision["decision"] != "block":
                    dispatched.append(label)
            assert dispatched == ["notes", "wc-c", "grep-c"], dispatched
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
