"""Profile declarations, fake application module and task negotiation for SDK tests."""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from aw_sdk import Instance
from aw_sdk.profile_source import ProfileSource
from aw_sdk.sources import LanguageSource
from source_fixture import FakeTask

MODULE = "aw_profile_runtime_demo"
CONTINUE = {"decision": "continue", "coverage": "checked"}
BLOCK = {"decision": "block", "coverage": "checked"}


def target(
    module: str = "profile_demo",
    qualname: str = "run",
    *,
    call: str = "sync",
    hooks: dict[str, Any] | None = None,
    fields: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": qualname,
        "module": module,
        "qualname": qualname,
        "call": call,
        "hooks": {"session.start": capability()} if hooks is None else hooks,
        "fields": {} if fields is None else fields,
        **extra,
    }


def capability(
    *effects: str, actions: tuple[str, ...] = (), mode: str = "observe"
) -> dict:
    return {
        "mode": mode,
        "effects": ["observe", *effects],
        "failure_actions": list(actions),
    }


def document(*targets: dict[str, Any], origin: str = "builtin") -> dict[str, Any]:
    return {
        "version": "aw-instrumentation-profile/v1alpha1",
        "id": "test.python-profile",
        "origin": origin,
        "runtime": "python",
        "package": {"name": "profile-demo", "versions": ">=1.2,<2"},
        "targets": list(targets),
    }


def field(path: str, codec: str = "text") -> dict[str, str]:
    return {"from": path, "codec": codec}


def submit_target() -> dict:
    return target(
        MODULE,
        "prompt",
        call="async",
        hooks={"input.submit": capability("block", actions=("block",), mode="control")},
        fields={
            "prompt": field("arg.0"),
            "session_id": field("arg.1"),
            "turn_id": field("arg.2"),
        },
    )


def tool_target(
    name: str = "run",
    *,
    call: str = "async",
    codec: str = "json",
    result: dict[str, str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return target(
        MODULE,
        name,
        call=call,
        hooks={
            "tool.before": capability(
                "block", "replace_input", actions=("block", "report"), mode="control"
            ),
            "tool.after": capability(
                "replace_result", actions=("withhold_result", "report"), mode="control"
            ),
        },
        fields={
            "tool_name": {"const": "run"},
            "input": field("arg.0", codec),
            "result": result or field("result", "json"),
        },
        **extra,
    )


def observed_stream(name: str = "stream", *, call: str = "async_iter") -> dict:
    spec = tool_target(name, call=call)
    spec["hooks"]["tool.after"] = capability()
    return spec


def load_module() -> types.ModuleType:
    module = types.ModuleType(MODULE)
    sys.modules[MODULE] = module
    return module


class ProfileFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.module = load_module()
        self.addCleanup(sys.modules.pop, MODULE, None)
        metadata = patch("aw_sdk.profile_source.version", return_value="1.5.2")
        metadata.start()
        self.addCleanup(metadata.stop)
        self.tasks: list[FakeTask] = []

    async def drain_requests(
        self, profile: ProfileSource, *, exclude: set[asyncio.Task] | None = None
    ) -> None:
        pending = profile._requests.difference(exclude or ())
        await asyncio.wait_for(asyncio.gather(*pending), 2)

    def fake_language(
        self,
        profile: ProfileSource,
        handler: Any,
        routes: list[dict] | None,
        *,
        on_approval_requested: Any = None,
    ) -> LanguageSource:
        source = LanguageSource(
            Instance(
                endpoint="/unused/aw.sock",
                target="app",
                availability=profile.availability,
                capabilities=profile.capabilities,
                install=lambda _: True,
                on_approval_requested=on_approval_requested,
            )
        )
        source.instance.state = "ready"

        negotiated = (
            [
                {"event": event, "step": "$aw.observe", "on_error": "report"}
                for event in profile.hooks
            ]
            if routes is None
            else routes
        )
        source.instance.connection = {"routes": {"hooks": negotiated}}

        async def open_task(**options: Any) -> FakeTask:
            task = FakeTask(handler)
            task.binding = {"instance_id": f"task-{len(self.tasks)}"}
            task.routes["hooks"] = negotiated
            self.tasks.append(task)
            await source.instance.installed(task.routes, install=options.get("install"))
            return task

        source.connect = AsyncMock(return_value=True)
        source.instance.task = open_task
        return source

    async def activate(
        self,
        declarations: list[dict],
        handler: Any,
        *,
        routes: list[dict] | None = None,
        origin: str = "builtin",
        **options: Any,
    ) -> ProfileSource:
        profile = ProfileSource.probe(document(*declarations, origin=origin), **options)
        self.addAsyncCleanup(profile.teardown)
        profile.install()
        profile.verify()
        await profile.activate(
            self.fake_language(
                profile,
                handler,
                routes,
                on_approval_requested=options.get("on_approval_requested"),
            )
        )
        return profile
