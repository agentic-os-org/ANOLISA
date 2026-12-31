"""Register AW callbacks through the Hermes native shell-hook bridge."""

import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
from typing import Any


from . import aw_result
from .aw_gateway_lifecycle import LIFECYCLE_EVENTS, observe_command, payload

EVENTS = {**LIFECYCLE_EVENTS, "tool.before": "pre_tool_call", "tool.after": "post_tool_call"}


def callback_event(hook: dict[str, Any], final_result: bool) -> str:
    """Select the native registry entry for one managed policy step."""
    if hook.get("replace_result"):
        if hook["event"] != "tool.after":
            raise ValueError("AW replacements require a completed tool")
        if not final_result:
            return "transform_tool_result"
    return EVENTS[hook["event"]]


def _read_private_json(path: str) -> Any:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        metadata = os.fstat(handle.fileno())
        if (not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_size > 1024 * 1024):
            raise ValueError("unsafe AW Hermes private file: " + path)
        data = handle.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("oversized AW Hermes private file: " + path)
    return json.loads(data)


def _read_launch(path: str) -> dict[str, Any]:
    launch = _read_private_json(path)
    if launch.get("schema") != "aw-hermes/v1alpha1":
        raise ValueError("unsupported AW Hermes launch schema")
    for key in ("binary", "binding", "profile", "cwd", "ready_path"):
        if not isinstance(launch.get(key), str) or not Path(launch[key]).is_absolute():
            raise ValueError("AW Hermes launch paths must be absolute")
    if not isinstance(launch.get("hooks"), list):
        raise ValueError("AW Hermes launch hooks must be a list")
    if not isinstance(launch.get("token"), str) or not launch["token"]:
        raise ValueError("AW Hermes launch has no readiness token")
    revision = launch.get("revision")
    if (not isinstance(revision, str) or len(revision) not in (40, 64)
            or any(char not in "0123456789abcdefABCDEF" for char in revision)):
        raise ValueError("AW Hermes launch revision must be a full Git object ID")
    return launch


def _gateway_run(argv: list[str]) -> bool:
    from hermes_cli._parser import build_top_level_parser, command_argv

    if command_argv(argv)[:1] != ["gateway"]:
        return False
    from hermes_cli.subcommands.gateway import build_gateway_parser

    parser, subcommands, _ = build_top_level_parser()
    build_gateway_parser(subcommands, cmd_gateway=None, cmd_proxy=None, cmd_gateway_enroll=None)
    args = parser.parse_args(argv)
    return args.command == "gateway" and args.gateway_command in (None, "run")


def register(ctx: Any) -> None:
    """Register managed hooks or the opt-in native Gateway connection."""
    session = sys.modules.get("_aw_hermes_session")
    if session is None:
        if hasattr(ctx, "register_rpc"):
            from . import aw_gateway
            config = os.environ.get("AW_HERMES_GATEWAY_CONFIG")
            if config is not None and not _gateway_run(sys.argv[1:]):
                config = None
            global start_sdk
            start_sdk = aw_gateway.register(ctx, _read_launch, gateway_config=config)
        return

    from agent.shell_hooks import ShellHookSpec, _make_callback
    from .aw_identity import runtime_revision
    from hermes_constants import get_hermes_home

    launch = _read_launch(session.launch_path)
    if runtime_revision() != launch["revision"]:
        raise ValueError("AW Hermes checkout changed after launch preparation")
    if get_hermes_home().resolve() != Path(launch["profile"]):
        raise ValueError("AW Hermes launch profile changed")
    if Path.cwd().resolve() != Path(launch["cwd"]):
        raise ValueError("AW Hermes launch working directory changed")

    before_hooks = [hook for hook in launch["hooks"] if hook["event"] == "tool.before"]

    def route(name):
        runtime = getattr(session, "reload_runtime", None)
        return aw_result.before_action(before_hooks, name, runtime.before_plan if runtime else None)

    session.guards_before = lambda name: route(name) == "block"
    callbacks = []
    seen = set()
    for hook in launch["hooks"]:
        event = hook.get("event")
        if event == "compact.before":
            # The Gateway prime receipt covers its private summary dispatch.
            continue
        step = hook.get("step")
        action = hook.get("on_error")
        timeout = hook.get("timeout")
        if (event not in EVENTS or not isinstance(step, str) or not step
                or (action not in ("report", "block") and not (event == "tool.after" and action == "withhold_result" and launch.get("final_result")))
                or isinstance(timeout, bool) or not isinstance(timeout, int)
                or not 1 <= timeout <= 300 or (event, step) in seen):
            raise ValueError("invalid AW Hermes callback registration")
        seen.add((event, step))
        native_event = callback_event(hook, launch.get("final_result", False))
        if event == "tool.after" and launch.get("final_result"):
            # Receipt and discovery still attest the registered Hook. Evaluation occurs
            # after other plugins' transforms at the verified model-history boundary.
            from .aw_result import remember_post
            callbacks.append((native_event, remember_post))
            continue
        command_args = [
            launch["binary"], "hook", "--binding", launch["binding"],
            "--adapter", "hermes", "--event", event, "--step", step, "--on-error", action,
        ]
        if event in LIFECYCLE_EVENTS:
            callbacks.append((native_event, _lifecycle_callback(event, command_args, timeout)))
            continue
        command = shlex.join(command_args)
        if native_event == "transform_tool_result":
            callbacks.append((native_event, _replacement_callback(launch, hook)))
            continue
        spec = ShellHookSpec(
            event=native_event, command=command, timeout=timeout,
            fail_closed=action == "block",
        )
        callback = _input_callback(spec, session) if event == "tool.before" else _make_callback(spec)
        if getattr(session, "skills", None) is not None and event == "tool.before":
            callback = (session.skills.dynamic_callback(
                spec, lambda response, result: _record_input(response, result, session)
            ) if launch.get("reloadable")
                        else session.skills.callback(callback, hook))
        if event == "tool.before":
            callback = _before_callback(callback, route, session, spec)
        callbacks.append((native_event, callback))

    # Hermes owns callback order, tool concurrency, timeout handling and the
    # interpretation of stdout/exit 2. AW does not introduce another scheduler.
    for event, callback in callbacks:
        ctx.register_hook(event, callback)
    if launch.get("final_result"):

        def final(ids, name, args, result, outcome):
            payload = aw_result.payload(launch["cwd"], ids, name, args, result, outcome)
            runtime = getattr(session, "reload_runtime", None)
            return aw_result.evaluate(launch, launch["binding"], payload, runtime.result_plan if runtime else None)

        restores = aw_result.install(final)

        def restore():
            for module, name, original, installed in reversed(restores):
                if getattr(module, name) is installed:
                    setattr(module, name, original)

        ctx.on_unload(restore)
    receipt = {"version": 1, "adapter": "hermes", "token": launch["token"],
               "pid": os.getpid(), "hooks": len(callbacks)}
    with tempfile.NamedTemporaryFile(mode="w", dir=Path(launch["ready_path"]).parent) as handle:
        json.dump(receipt, handle)
        handle.flush()
        os.fsync(handle.fileno())
        try:
            os.link(handle.name, launch["ready_path"])
        except FileExistsError:
            # Native rediscovery replaces callbacks but retains this session's receipt.
            if _read_private_json(launch["ready_path"]) != receipt:
                raise ValueError("AW Hermes readiness receipt belongs to another registration") from None


def _lifecycle_callback(event: str, command: list[str], timeout: int) -> Any:
    def callback(session_id: str = "", **native: Any) -> None:
        event_payload = payload(event, session_id, os.getcwd(), native)
        if event_payload is not None:
            observe_command(command, event_payload, timeout)

    return callback


def _before_callback(invoke, route, session, spec):
    def callback(**values):
        action = route(values.get("tool_name"))
        if action == "block":
            return invoke(**values)
        runtime = getattr(session, "reload_runtime", None)
        empty = runtime is not None and runtime.before_plan is not None and not runtime.before_plan["groups"]
        if action == "report":
            try:
                result = invoke(**values)
                if result is None:
                    return None
            except Exception:
                pass
            aw_result.LOG.warning("AW Hermes tool observation unavailable")
        if empty:
            aw_result.close_empty(spec, values)
        return None
    return callback


def _input_callback(spec: Any, session: Any) -> Any:
    def callback(**kwargs: Any) -> Any:
        from agent.shell_hooks import _evaluate_result, _serialize_payload, _spawn
        response = _spawn(spec, _serialize_payload(spec.event, kwargs))
        result = _evaluate_result(spec, response)
        _record_input(response, result, session)
        return result
    return callback


def _record_input(response: Any, result: Any, session: Any) -> None:
    if response and response.get("stderr"):
        aw_result.LOG.warning("AW Hermes pre-tool callback reported a diagnostic")
    if isinstance(result, dict) and result.get("action") == "modify":
        raw = json.loads(response["stdout"])
        if response["returncode"] == 0 and raw.get("aw_checked_input") is True:
            cell = session.rewritten_input.get()
            if cell is not None:
                cell["input"] = json.dumps(result["args"], sort_keys=True)


def _replacement_callback(launch: dict[str, Any], hook: dict[str, Any]) -> Any:
    """Use Hermes' final model-bound string seam, preserving its native deadline."""
    argv = [launch["binary"], "hook", "--binding", launch["binding"],
            "--adapter", "hermes", "--event", "tool.after", "--step", hook["step"],
            "--on-error", hook["on_error"]]

    def callback(tool_name: str = "", args: Any = None, result: str = "",
                 session_id: str = "", **kwargs: Any) -> str | None:
        payload = {"hook_event_name": "transform_tool_result", "cwd": str(Path.cwd()),
                   "session_id": session_id, "tool_name": tool_name, "tool_input": args,
                   "extra": {**kwargs, "result": result}}
        try:
            completed = subprocess.run(argv, input=json.dumps(aw_result.project_input(payload, [hook])).encode(),
                capture_output=True, timeout=hook["timeout"], check=False)
            if completed.returncode != 0:
                raise ValueError("AW replacement unavailable")
            return aw_result.replacement(json.loads(completed.stdout), best_effort=hook.get("assurance") == "best_effort")
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            print("AW Hermes result replacement failed", file=sys.stderr)
            return aw_result.WITHHELD if aw_result.protects_result([hook], tool_name) else None

    return callback
