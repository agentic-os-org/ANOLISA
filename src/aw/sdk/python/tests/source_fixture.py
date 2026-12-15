"""Source sessions using a controllable in-memory Task."""

import json
from pathlib import Path

from aw_sdk.sources import LanguageSource


class FakeTask:
    def __init__(self, handler, *, fallback: bool = False) -> None:
        self._handler = handler
        self.fallback = fallback
        self.closed = False
        self.routes = {"events": {}, "hooks": []}
        self.events: list[tuple[str, dict]] = []

    def _active_scope(self) -> bool:
        return not self.fallback and not self.closed

    async def emit(self, event: str, payload: dict, *, string_binding: bool = False) -> dict[str, str]:
        self.events.append((event, payload))
        return await self._handler(event, payload)

    async def close(self) -> None:
        self.closed = True


def fake_source(handler, *, events=None, availability: str = "required", fallback: bool = False):
    kwargs = {"events": events} if events is not None else {}
    source = LanguageSource.create(
        endpoint="/tmp/nonexistent-aw.sock",
        target="app",
        availability=availability,
        **kwargs,
    )
    source.instance.state = "detached" if fallback else "ready"
    tasks: list[FakeTask] = []

    async def open_task(**_: object) -> FakeTask:
        task = FakeTask(handler, fallback=fallback)
        task.routes["hooks"] = [{"event": event} for event in source.instance.capabilities["events"]]
        task.binding = {"instance_id": f"task-{len(tasks)}"}
        tasks.append(task)
        return task

    source.instance.task = open_task  # type: ignore[method-assign]
    return source, tasks


def configure_approval_policy(config: dict) -> None:
    """Use a short native prompt and a slow-human tool approval in Service tests."""
    before = config["spec"]["events"]["tool.before"]
    before.update(budget_ms=800, approval_timeout_ms=5000)
    before["steps"] = [
        {
            "id": "ask",
            "provider": "p",
            "operation": "approval",
            "effects": ["ask"],
            "on_error": "block",
        },
        before["steps"][0],
    ]
    config["spec"]["events"] = {
        "tool.before": before,
        "permission.request": {
            "enabled": True,
            "match": {"tools": ["native:sdk:Shell"]},
            "approval_timeout_ms": 500,
            "steps": [],
        },
    }


def read_provider_log(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
