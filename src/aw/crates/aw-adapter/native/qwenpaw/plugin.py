"""QwenPaw App middleware; native scheduling and permissions retain authority."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
import uuid
from typing import Any, AsyncGenerator, Callable

from agentscope.message import TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.tool import ToolChunk, ToolResponse

from .aw_skill import metadata as skill_metadata, skill_context, verify as verify_skill


def withheld_response(call_id):
    return ToolResponse(
        id=call_id, state=ToolResultState.ERROR,
        content=[TextBlock(text="AW withheld the tool result because output processing failed. "
                                "Check whether the operation completed before retrying.")],
    )


def unavailable_tool(call_id):
    return ToolResponse(
        id=call_id, state=ToolResultState.DENIED,
        content=[TextBlock(text="AW was not ready. The tool was not executed.")],
    )


def final_chunk(response):
    """Stream the reviewed body once when the native chunks were suppressed."""
    return ToolChunk.model_validate({**response.model_dump(mode="json"), "is_last": True})


def selects_tool(hook, name):
    names = {"*", "native:qwenpaw:*", "native:qwenpaw:" + name}
    if not name.startswith("native:"):
        names.add(name)
    return all(names.intersection(hook.get(key, ["*"])) for key in ("event_tools", "step_tools"))


def active_step(hook):
    return hook.get("step") != "$aw.observe" and not hook.get("shadow", {}).get("only")


def enforces_tool(hook, name, *, streaming=False):
    if streaming and hook.get("replace_result") and hook.get("delivery_tools"):
        hook = {**hook, "step_tools": hook["delivery_tools"]}
    return active_step(hook) and selects_tool(hook, name)


def holds_output(hook, *, streaming):
    if hook.get("protects_result") is True:
        return True
    if hook.get("assurance") == "best_effort":
        return streaming and hook.get("replace_result", False)
    return hook.get("replace_result", False) or hook["on_error"] == "withhold_result"


def tool_event(hooks, event, name):
    """Keep the full callback order when any active or shadow step opens the event."""
    ordered = [h for h in hooks if h["event"] == event]
    for hook in ordered:
        shadow = hook.get("shadow", {})
        if (not shadow.get("only") and selects_tool(hook, name)) or (shadow and selects_tool(shadow, name)):
            return ordered
    return []


def validate_hooks(config: dict[str, Any]) -> None:
    """Apply the same native route contract at launch and task handoff."""
    if not isinstance(config.get("hooks"), list):
        raise ValueError("AW plugin configuration requires hooks")
    for hook in config["hooks"]:
        if not isinstance(hook, dict):
            raise ValueError("AW Hook route must be an object")
        if hook.get("event") not in {
            "session.start", "input.submit", "tool.before", "tool.after", "turn.stop", "model.before_request", "compact.before",
        }:
            raise ValueError("Unsupported AW native event")
        if not isinstance(hook.get("step"), str) or not hook["step"]:
            raise ValueError("AW step must be a nonempty string")
        if hook.get("on_error") not in {"report", "block", "withhold_result"}:
            raise ValueError("Invalid AW failure policy")
        if type(hook.get("budget_ms")) is not int or not 1 <= hook["budget_ms"] <= 55000:
            raise ValueError("AW native budget must be 1..55000 ms")
        if type(hook.get("replace_result", False)) is not bool:
            raise ValueError("AW result replacement must be boolean")
        if hook.get("replace_result", False) and hook["event"] != "tool.after":
            raise ValueError("AW result replacement requires tool.after")


def validate_model_stack(config, denied=ValueError):
    if any(hook["event"] == "model.before_request" for hook in config["hooks"]):
        from .version import verified_model_stack

        if not verified_model_stack():
            raise denied("AW requires the verified QwenPaw model stack")


class CallbackFailure(RuntimeError):
    """A fixed adapter failure code, separate from a native policy denial."""


async def observe_session_start(started, session, hooks, scope):
    observers = [hook for hook in hooks if hook["event"] == "session.start"]
    if not observers:
        return
    if not isinstance(session, str) or not session.strip() or len(session.encode()) > 512:
        raise CallbackFailure("invalid_session_id")
    if session in started:
        return
    # Claim before awaiting a callback: concurrent Agents can share a session.
    started.add(session)
    payload = {"event": "session.start", "seam": "on_reply", "session_id": session}
    for hook in observers:
        try:
            code, stdout, _ = await scope.invoke_native(hook, payload)
            if code or stdout.strip():
                raise CallbackFailure("invalid_session_start_response")
        except (OSError, TimeoutError, ValueError, RuntimeError) as error:
            logging.getLogger(__name__).error(
                "AW session.start step %s failed: %s", hook["step"], type(error).__name__
            )


def adopt_reply(
    hook: dict[str, Any], payload: dict[str, Any], reply: tuple[int, bytes, bytes]
) -> ToolResponse | dict | None:
    code, stdout, stderr = reply
    # The last callback can deliver a rewrite from an earlier matching step.
    # Only the Service knows the accumulated decision for this ordered event.
    if not active_step(hook):
        return None
    if stderr:
        sys.stderr.buffer.write(stderr)
        sys.stderr.buffer.flush()
    try:
        directive = json.loads(stdout) if stdout.strip() else None
    except (ValueError, UnicodeDecodeError):
        directive = None
    if isinstance(directive, dict) and (
        directive.get("action") in ("ask", "approve")
        or directive.get("decision") == "ask"
    ):
        raise CallbackFailure("unsupported_approval")
    if code == 2 and hook["event"] == "tool.before":
        reason = (stderr or stdout).decode(errors="replace").strip()
        return ToolResponse(
            state=ToolResultState.DENIED,
            content=[TextBlock(text=reason or "Denied by AW")],
        )
    if code != 0:
        raise CallbackFailure(f"native_exit_{code}")
    if (hook["event"] == "tool.before" and isinstance(directive, dict)
            and "aw_updated_input" in directive):
        if set(directive) != {"aw_updated_input"} or not isinstance(directive["aw_updated_input"], dict):
            raise CallbackFailure("invalid_input_replacement")
        return directive
    if hook["event"] == "tool.after" and directive == {"aw_withheld": True}:
        return withheld_response(payload["tool_call"]["id"])
    if hook["event"] == "tool.after" and isinstance(directive, dict) and "aw_replacement" in directive:
        try:
            return ToolResponse.model_validate(directive["aw_replacement"])
        except (ValueError, TypeError) as error:
            raise CallbackFailure("invalid_result_replacement") from error
    if stdout.strip() and hook.get("replace_result"):
        raise CallbackFailure("invalid_result_replacement")
    return None

def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class AwToolMiddleware(MiddlewareBase):
    """Observe completed native responses or deny entry with the AW exit-2 convention."""

    def __init__(self, config: dict[str, Any], hook: dict[str, Any]) -> None:
        self.config = config
        self.hook = hook
        self.scope = None

    async def _invoke(self, payload: dict[str, Any]) -> tuple[int, bytes, bytes]:
        if self.scope is not None:
            from .aw_scope import ScopeTransportFailure
            try:
                return await self.scope.invoke_native(self.hook, payload)
            except ScopeTransportFailure as error:
                raise CallbackFailure("scope_transport_failure") from error
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
        if len(encoded) > 1024 * 1024:
            raise CallbackFailure("native_input_limit")
        proc = await asyncio.create_subprocess_exec(
            self.config["executable"],
            "hook",
            "--adapter", "qwenpaw",
            "--binding", self.config["binding"],
            "--event", self.hook["event"],
            "--step", self.hook["step"],
            "--on-error", self.hook["on_error"],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(encoded),
                timeout=(self.hook["budget_ms"] + 3000) / 1000,
            )
        except BaseException:
            if proc.returncode is None:
                _kill_group(proc)
            await proc.wait()
            raise
        return proc.returncode, stdout, stderr

    async def _run(self, payload: dict[str, Any]) -> ToolResponse | None:
        payload = {**payload, **skill_metadata()}
        try:
            result = adopt_reply(self.hook, payload, await self._invoke(payload))
            if self.hook["event"] == "tool.before" and (result is None or isinstance(result, dict)):
                verify_skill()
            return result
        except (OSError, TimeoutError, CallbackFailure) as error:
            code = str(error) if isinstance(error, CallbackFailure) else type(error).__name__
            logging.getLogger(__name__).error(
                "AW %s step %s failed: %s; on_error=%s",
                self.hook["event"], self.hook["step"], code, self.hook["on_error"],
            )
            if not active_step(self.hook):
                return None
            # Managed transport failures retain the configured action until the
            # Host confirms a skip. Public attachments isolate unrelated calls.
            tool_name = payload["tool_call"]["name"]
            selected = not self.config.get("deferred_plugin") or selects_tool(self.hook, tool_name)
            if self.hook["event"] == "tool.after":
                if selected and self.hook["on_error"] == "withhold_result":
                    raise CallbackFailure("strict_posttool_failed") from error
                # A failed final callback also loses any earlier mandatory replacement.
                earlier = self.hook.get("replace_result") and any(
                    h.get("protects_result") and enforces_tool(h, tool_name)
                    for h in self.config.get("hooks", ())
                )
                if earlier or (selected and holds_output(self.hook, streaming=False)):
                    raise CallbackFailure("unconfirmed_result_replacement") from error
            if not selected:
                return None
            if self.hook["event"] == "tool.before" and self.hook["on_error"] == "block":
                return ToolResponse(
                    state=ToolResultState.DENIED,
                    content=[TextBlock(text="AW hook failed; configured failure action blocked the tool")],
                )
            return None

    @skill_context
    async def on_acting(
        self,
        agent: Any,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        """Leave onion nesting, streaming chunks and independent tool concurrency unchanged."""
        call = input_kwargs["tool_call"]
        session_id = agent.state.session_id
        payload = {
            "event": self.hook["event"],
            "session_id": session_id,
            "tool_call": call.model_dump(mode="json"),
        }
        if self.hook["event"] == "tool.before":
            denied = await self._run(payload)
            if isinstance(denied, dict) and "aw_updated_input" in denied:
                call.input = json.dumps(denied["aw_updated_input"], ensure_ascii=False, allow_nan=False)
                denied = None
            if denied is not None:
                yield denied
                return
        async for item in next_handler():
            # ToolChunk is intermediate; ToolResponse is the completed native result.
            if self.hook["event"] == "tool.after" and isinstance(item, ToolResponse):
                replacement = await self._run({**payload, "tool_call": call.model_dump(mode="json"), "tool_response": item.model_dump(mode="json")})
                if replacement is not None:
                    item = replacement
            yield item


class AwReloadMiddleware(MiddlewareBase):
    """Track whole requests and actual tool generators independently of policy steps."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config

    async def lifecycle(self, phase: str, key: str, *, tool_name: str | None = None) -> bool:
        request = {"phase": phase, "key": key, "pid": os.getpid()}
        if tool_name is not None:
            request["tool_name"] = tool_name
        payload = json.dumps(request).encode()
        proc = await asyncio.create_subprocess_exec(
            self.config["executable"], "bridge", "--adapter", "qwenpaw",
            "--binding", self.config["binding"], stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(payload), timeout=3)
            if proc.returncode:
                raise CallbackFailure(f"lifecycle_{phase}_failed: {stderr.decode(errors='replace')}")
            # Missing or incompatible receipts cannot authorize raw streaming.
            return tool_name is not None and stdout.strip() != b"false"
        finally:
            if proc.returncode is None:
                _kill_group(proc)
                await proc.wait()

    async def on_reply(self, agent: Any, input_kwargs: dict[str, Any], next_handler: Callable[..., AsyncGenerator[Any, None]]) -> AsyncGenerator[Any, None]:
        key = str(uuid.uuid4())
        await self.lifecycle("request_start", key)
        generator = next_handler(**input_kwargs)
        finished = False
        try:
            async for item in generator:
                yield item
            finished = True
        finally:
            # AgentScope's wrapper does not propagate aclose to all children.
            # Only normal exhaustion proves completion; other exits stay busy.
            await generator.aclose()
            if finished:
                await self.lifecycle("request_end", key)

    @skill_context
    async def on_acting(self, agent: Any, input_kwargs: dict[str, Any], next_handler: Callable[..., AsyncGenerator[Any, None]]) -> AsyncGenerator[Any, None]:
        import hashlib
        call = input_kwargs["tool_call"]
        session = agent.state.session_id
        # This identity need only be consistent within this middleware's lifetime.
        key = hashlib.sha256(json.dumps([session, call.id]).encode()).hexdigest()
        protected = await self.lifecycle("tool_start", key, tool_name=call.name)
        payload = {"session_id": session, "tool_call": call.model_dump(mode="json")}
        before = AwToolMiddleware(self.config, {"event": "tool.before", "step": "$aw.dispatch", "on_error": "block", "budget_ms": 55000})
        after = AwToolMiddleware(self.config, {"event": "tool.after", "step": "$aw.dispatch", "on_error": "report", "budget_ms": 55000})
        generator = None
        finished = False
        response = None
        terminal_chunk = None
        try:
            denied = await before._run({**payload, "event": "tool.before"})
            if isinstance(denied, dict) and "aw_updated_input" in denied:
                call.input = json.dumps(denied["aw_updated_input"], ensure_ascii=False, allow_nan=False)
                payload["tool_call"] = call.model_dump(mode="json")
                denied = None
            if denied is not None:
                replacement = await after._run({**payload, "event": "tool.after", "tool_response": denied.model_dump(mode="json")})
                finished = True
                yield replacement or (withheld_response(call.id) if protected else denied)
                return
            generator = next_handler(**input_kwargs)
            # Callback failures do not prove that the native generator finished.
            while True:
                try:
                    item = await anext(generator)
                except StopAsyncIteration:
                    finished = True
                    break
                if response is not None or (terminal_chunk is not None and not isinstance(item, ToolResponse)):
                    raise CallbackFailure("native_output_after_final_response")
                if isinstance(item, ToolResponse):
                    replacement = await after._run({**payload, "event": "tool.after", "tool_response": item.model_dump(mode="json")})
                    # QwenPaw's Coordinator stops pulling at the final response.
                    # Exhaust the native stream before publishing that response.
                    response = replacement or (withheld_response(call.id) if protected else item)
                elif isinstance(item, ToolChunk) and item.state in (ToolResultState.ERROR, ToolResultState.INTERRUPTED):
                    # Coordinator also stops on these chunks. Toolkit may still
                    # yield its accumulated response and await native cleanup.
                    terminal_chunk = item
                elif not protected:
                    yield item
        except Exception:
            if protected:
                # Coordinator renders native exception text as a tool response.
                raise CallbackFailure("AW could not verify the tool result") from None
            raise
        finally:
            if generator is not None:
                try:
                    await generator.aclose()
                except Exception:
                    if protected:
                        raise CallbackFailure("AW could not confirm native cleanup") from None
                    raise
            # A final response or wrapper closure cannot prove native cleanup.
            # Release only on normal exhaustion or denial before native entry.
            if finished:
                await self.lifecycle("tool_end", key)
        if protected:
            response = response or withheld_response(call.id)
            yield final_chunk(response)
        elif terminal_chunk is not None:
            yield terminal_chunk
        if response is not None:
            yield response


class AwPlugin:
    """Validate once, then register factories which perform no configuration I/O."""

    def register(self, api: Any) -> None:
        if api.config.get("enabled") is False:
            raise RuntimeError("QwenPaw configuration disables the AW plugin")
        descriptor = Path(__file__).with_name("aw-attachment.json")
        if descriptor.exists():
            # A hot-installed App cannot inherit environment added after startup.
            metadata = descriptor.lstat()
            if not descriptor.is_file() or descriptor.is_symlink() or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
                raise RuntimeError("Unsafe AW attachment descriptor")
            config = json.loads(descriptor.read_text())
        else:
            config = json.loads(Path(os.environ["AW_NATIVE_CONFIG"]).read_text())
        for key in ("executable", "binding", "ready_path", "ready_token"):
            if not isinstance(config.get(key), str) or not config[key]:
                raise ValueError(f"AW plugin configuration requires {key}")
        validate_hooks(config)
        validate_model_stack(config)
        if not config.get("resident") and any(h["event"] == "model.before_request" for h in config["hooks"]):
            raise ValueError("AW model checks require resident App replies")
        if config.get("resident"):
            if config.get("reloadable"):
                raise RuntimeError("AW resident task scopes require a non-reloadable QwenPaw binding")
            from .aw_native import install_guard
            from .aw_resident import ResidentMiddleware
            install_guard()
            api.register_middleware(
                lambda ctx, agent_config: ResidentMiddleware(config, AwToolMiddleware, ctx),
                priority=0,
            )
        elif config.get("reloadable"):
            api.register_middleware(lambda ctx, agent_config: AwReloadMiddleware(config), priority=0)
        for hook in ([] if config.get("resident") else config["hooks"]):
            def factory(ctx: Any, agent_config: Any, hook: dict = hook) -> AwToolMiddleware:
                return AwToolMiddleware(config, hook)

            api.register_middleware(factory, priority=100)
        # The native App invokes startup hooks only after load_all_plugins has
        # completed and its plugin registry is published. Registration alone
        # would also succeed before the loader finishes or rolls a plugin back.
        api.register_startup_hook("aw-ready", lambda: self._startup(config) if config.get("reloadable") or config.get("resident_policy_reload") else self._ready(config))

    @staticmethod
    async def _startup(config: dict[str, Any]) -> None:
        if config.get("reloadable"):
            await AwReloadMiddleware(config).lifecycle("ready", "")
        if config.get("resident_policy_reload"):
            from .aw_scope import Scope
            await Scope({**config, "adapter": "qwenpaw"}).ready()
        AwPlugin._ready(config)

    @staticmethod
    def _ready(config: dict[str, Any]) -> None:
        path = Path(config["ready_path"])
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=".aw-ready-", delete=False,
            ) as output:
                temporary = Path(output.name)
                json.dump({
                    "version": 1, "adapter": "qwenpaw", "pid": os.getpid(),
                    "token": config["ready_token"], "hooks": len(config["hooks"]),
                }, output)
                output.write("\n")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


plugin = AwPlugin()
