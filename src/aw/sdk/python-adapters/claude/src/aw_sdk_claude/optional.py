"""Run optional tool callbacks directly on Claude's native SDK conversation."""

from collections.abc import AsyncIterable, Callable
from dataclasses import replace
import logging
import os
from pathlib import Path
from typing import Any

from aw_sdk import AwError, Instance
from aw_sdk.client import Task
from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

from aw_sdk_claude._native.aw_claude import Bridge
from aw_sdk_claude._native.aw_resident import DetachedClient


def optional_tools(routes: dict) -> bool:
    hooks = routes.get("hooks")
    return isinstance(hooks, list) and all(
        hook.get("assurance") == "best_effort" and hook["event"] in {"tool.before", "tool.after"}
        for hook in hooks
    )


class ToolBridge(Bridge):
    task: Task

    async def callback(self, payload: dict, call_id: str | None, context: dict) -> dict:
        try:
            result = await super().callback(payload, call_id, context)
            return {} if payload.get("hook_event_name") == "PreToolUse" else result
        except Exception as error:
            logging.getLogger(__name__).warning("AW optional tool callback failed: %s", type(error).__name__)
            return {}

    async def _transport(self, hook: dict, payload: dict) -> tuple[int, bytes]:
        code, output, _ = await self.task.invoke_native(hook, payload)
        return code, output


class OptionalToolClient(DetachedClient):
    """Attach only selected native hooks, without an invocation ledger or model relay."""

    def __init__(self, options: ClaudeAgentOptions, check_open: Callable[[], None], instance: Instance) -> None:
        super().__init__(options, check_open)
        self._aw_instance = instance
        self._aw_native_options = self.options
        self._aw_task = None

    async def connect(self, prompt: str | AsyncIterable[dict[str, Any]] | None = None) -> None:
        self._aw_check_open()
        if self._aw_live or self._aw_task is not None:
            raise RuntimeError("Claude client is already connected")
        self._aw_opening = True
        try:
            options = self._aw_native_options
            bridge = ToolBridge({"hooks": []}, launch_bound=False)

            def install(routes: dict) -> bool:
                if not optional_tools(routes):
                    raise AwError("sdk_policy_changed")
                bridge.set_routes(routes["hooks"])
                return True

            try:
                self._aw_task = await self._aw_instance.task(
                    cwd=str(Path(options.cwd or os.getcwd()).resolve()),
                    environment={**os.environ, **options.env}, install=install,
                )
            except AwError as error:
                if not error.unavailable and error.code not in {"sdk_control_busy", "attachment_pending"}:
                    raise
                logging.getLogger(__name__).warning("AW optional attachment unavailable: %s", error.code)
                self.options = options
                await super().connect(prompt)
                return
            bridge.task = self._aw_task
            hooks = {name: list(matches) for name, matches in (options.hooks or {}).items()}
            for event, names in (("tool.before", ("PreToolUse",)),
                                 ("tool.after", ("PostToolUse", "PostToolUseFailure"))):
                steps = [hook for hook in bridge.config["hooks"] if hook["event"] == event]
                if steps:
                    timeout = 1 + sum(hook["budget_ms"] + 3000 for hook in steps) / 1000
                    for name in names:
                        hooks.setdefault(name, []).append(HookMatcher(hooks=[bridge.callback], timeout=timeout))
            self.options = replace(options, hooks=hooks)
            await super().connect(prompt)
        except BaseException:
            await self._aw_release()
            raise
        finally:
            self._aw_opening = False

    async def _aw_release(self) -> None:
        task, self._aw_task = self._aw_task, None
        if task is not None:
            await task.close_attachment()

    async def disconnect(self) -> None:
        try:
            await super().disconnect()
        finally:
            await self._aw_release()
