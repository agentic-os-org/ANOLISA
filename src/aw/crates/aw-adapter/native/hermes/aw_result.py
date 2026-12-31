"""Apply strict result policy before Hermes persists each tool history entry."""

from contextvars import ContextVar
from functools import wraps
import json
import logging
import subprocess
from typing import Any, NamedTuple

LOG = logging.getLogger(__name__)
WITHHELD = "AW result withheld"


class _Batch(NamedTuple):
    agent: Any
    task_id: str
    outcomes: dict


_batch = ContextVar("aw_hermes_result_batch", default=None)


def remember_post(**values):
    """Keep the native outcome alongside its call until the executor commits the batch."""
    batch = _batch.get()
    if batch is not None:
        key = (values.get("session_id"), values.get("api_request_id"), values.get("tool_call_id"))
        batch.outcomes[key] = {k: values[k] for k in (
            "status", "error_type", "error_message", "duration_ms", "middleware_trace"
        ) if k in values}


def tool_binding(resolve, values, name):
    binding = resolve(values)
    check = getattr(binding, "check_tool", None)
    if check is not None:
        check(name)
    elif (binding is not None and binding.final_result and binding.scope != binding.launch["binding"]
          and protects_result([h for h in binding.launch["hooks"] if "assurance" not in h], name)):
        check_delivery()
    return binding


def check_delivery():
    # A missing lifecycle observer does not affect the model-bound commit path.
    from agent import tool_executor
    from . import aw_gateway

    installed = {name: wrapper for module, name, _, wrapper in aw_gateway._restores if module is tool_executor}
    if "_commit_tool_result" not in installed or any(
            getattr(tool_executor, name, None) is not wrapper for name, wrapper in installed.items()):
        raise RuntimeError("AW Hermes tool result check is unavailable")


def selects(hook, name):
    # A connector batch has no single trustworthy tool identity.
    if not isinstance(name, str) or not name.strip() or len(name.encode()) > 512 or name == "tool_call":
        return True
    names = {"*", "native:hermes:*", f"native:hermes:{name}"}
    if not name.startswith("native:"):
        names.add(name)
    return all(key not in hook or not names.isdisjoint(hook[key])
               for key in ("event_tools", "step_tools"))


def enforces(hook, name):
    return (hook.get("step") != "$aw.observe" and not hook.get("shadow", {}).get("only")
            and selects(hook, name))


def opens(hook, name):
    shadow = hook.get("shadow")
    return ((not (shadow and shadow.get("only")) and selects(hook, name))
            or bool(shadow and selects(shadow, name)))


def protects_result(hooks, name):
    return any(hook["event"] == "tool.after"
               and (hook.get("protects_result") is True
                    or (hook.get("assurance") != "best_effort"
                        and (hook.get("replace_result") or hook.get("on_error") == "withhold_result")))
               and enforces(hook, name) for hook in hooks)


def before_action(hooks, name, plan=None):
    """Return the authority of the complete pre-tool event for this native identity."""
    observe = False
    if plan is not None:
        shadow = plan.get("shadow") or {}
        skill = plan.get("skill_check") if selects({"step_tools": ["skill_view"]}, name) else None
        if skill == "block":
            return "block"
        observe = plan.get("observe") or skill or (shadow and selects(shadow, name))
        hooks = (() if shadow.get("only") else
                 (step.get("result_policy") or {} for group in plan["groups"] for step in group))
    for hook in hooks:
        if enforces(hook, name) and not (hook.get("best_effort") or hook.get("assurance") == "best_effort"):
            return "block"
        observe = observe or hook.get("observe") or opens(hook, name)
    return "report" if observe else None


def binding_action(binding, name):
    if binding is not None:
        return before_action((hook for hook, _ in binding.before), name,
                             getattr(binding, "before_plan", None))


def guards_before(binding, name):
    return binding_action(binding, name) == "block"


def close_empty(spec, values, cwd=None):
    """Consume a reloadable chat correlation without serializing native arguments."""
    from agent.shell_hooks import ShellHookSpec, _serialize_payload, _spawn
    close = ShellHookSpec(event=spec.event, command=spec.command + " --close-event true",
                          timeout=spec.timeout, fail_closed=False)
    identity = {key: values.get(key) for key in
                ("tool_name", "session_id", "parent_session_id", "api_request_id", "tool_call_id")}
    try:
        payload = _serialize_payload(spec.event, {**identity, "args": {}})
        if cwd is not None:
            payload = json.dumps({**json.loads(payload), "cwd": cwd})
        response = _spawn(close, payload)
        if response["returncode"] == 0:
            return
    except Exception:
        pass
    LOG.warning("AW Hermes empty tool event cleanup failed")


def before_binding(resolve, values):
    """Dispatch observation inline and return only bindings that must guard native arguments."""
    name = values.get("tool_name")
    binding = tool_binding(resolve, values, name)
    action = binding_action(binding, name)
    if action == "block":
        binding.check()
        return binding
    plan = getattr(binding, "before_plan", None)
    close = plan is not None and not plan["groups"] and binding.scope == binding.launch["binding"]
    if not action and not close:
        return None
    try:
        binding.check()
    except Exception:
        LOG.warning("AW Hermes pre-tool binding unavailable")
        return None
    if action == "report":
        for hook, spec in binding.before:
            try:
                directive, response = binding.invoke(hook, spec, "pre_tool_call", values)
                if not directive and not response.get("returncode"):
                    if response.get("stderr"):
                        LOG.warning("AW Hermes pre-tool callback reported a diagnostic")
                    close = False  # Empty dispatch already closed the correlation.
                    continue
            except Exception:
                pass
            LOG.warning("AW Hermes tool observation unavailable")
    if close:
        close_empty(binding.before[0][1], values, binding.cwd)
    return None


def checked_input(response):
    try:
        return response["returncode"] == 0 and json.loads(response["stdout"]).get("aw_checked_input") is True
    except (ValueError, TypeError, AttributeError):
        return False


def replacement(reply, *, best_effort=False):
    if reply == {}:
        return None
    if isinstance(reply, dict):
        if reply.get("aw_withheld") is True:
            return WITHHELD
        if set(reply) == {"aw_replacement"} and isinstance(reply["aw_replacement"], str):
            return reply["aw_replacement"]
    raise ValueError("invalid Hermes result directive")


def select_result(hooks, payload, invoke, *, managed=False):
    result = payload["extra"]["result"]
    name = payload.get("tool_name")
    hooks = [hook for hook in hooks if hook["event"] == "tool.after"]
    # Managed launch records omit shadow selectors and may dispatch a reloaded policy.
    # Only SDK Tasks carry complete, immutable selectors for local dispatch.
    if not managed and not any(opens(hook, name) for hook in hooks):
        return result
    withheld = False
    any_strict = protects_result(hooks, name)
    for hook in hooks:
        strict = protects_result([hook], name) or (hook is hooks[-1] and any_strict)
        try:
            reply = json.loads(invoke(hook))
            value = replacement(reply, best_effort=hook.get("assurance") == "best_effort")
            if value is None:
                continue
            delivery = hook
            if hook.get("replace_result") and hook.get("delivery_tools"):
                delivery = {**hook, "step_tools": hook["delivery_tools"]}
            if not managed and not enforces(delivery, name):
                continue
            if reply.get("aw_withheld") is True:
                withheld = True
            else:
                result = value
        except Exception as error:
            LOG.warning("AW Hermes result check failed (%s), action=%s",
                        type(error).__name__, hook["on_error"])
            withheld |= strict
    return WITHHELD if withheld else result


def project_input(payload, hooks):
    if not any(hook.get("optional_tool_input") for hook in hooks):
        return payload
    args = payload["tool_input"]
    if len(json.dumps(args, ensure_ascii=False, separators=(",", ":")).encode()) <= 256 * 1024:
        return payload
    extra = {key: value for key, value in payload["extra"].items() if key != "args"}
    return {**payload, "tool_input": {"aw_input_omitted": True}, "extra": extra}


def protects_plan(plan, name):
    for group in plan["groups"]:
        for step in group:
            policy = step.get("result_policy")
            if policy is None:
                return True
            if (not policy.get("best_effort") and selects(policy, name)
                    and (policy["replaces_result"] or step["on_error"] == "withhold_result")):
                return True
    return False


def evaluate(launch, binding, payload, plan=None, *, check=None):
    hooks = launch["hooks"]
    if plan is not None:
        # The stable dispatch command serves many revisions. Use the admitted workspace policy
        # for local frame limits and for failures before the Service can answer.
        protected = protects_plan(plan, payload.get("tool_name"))
        hooks = [{**hook, "optional_tool_input": plan.get("optional_tool_input", False),
                  **({} if protected else {"assurance": "best_effort"})} for hook in hooks]

    def invoke(hook):
        if check is not None:
            check()
        return subprocess.run(
            [launch["binary"], "hook", "--binding", binding, "--adapter", "hermes",
             "--event", "tool.after", "--step", hook["step"], "--on-error", hook["on_error"]],
            input=json.dumps(project_input(payload, hooks), allow_nan=False).encode(), capture_output=True,
            timeout=hook["timeout"], check=True).stdout

    return select_result(hooks, payload, invoke, managed=True)


def install(evaluate_result):
    from agent import tool_executor

    def scoped_batch(original):
        @wraps(original)
        def run(agent, assistant_message, messages, effective_task_id, *args, **kwargs):
            # Hermes propagates this context to tool workers and native hook callbacks.
            token = _batch.set(_Batch(agent, effective_task_id, {}))
            try:
                return original(agent, assistant_message, messages, effective_task_id, *args, **kwargs)
            finally:
                _batch.reset(token)
        return run

    def checked(agent, task_id, call_id, name, args, result, status):
        try:
            ids = tool_executor.tool_hook_ids(agent, task_id, call_id)
            outcome = {"status": status}
            batch = _batch.get()
            if batch is not None:
                key = (ids["session_id"], ids["api_request_id"], ids["tool_call_id"])
                outcome.update(batch.outcomes.pop(key, {}))
            return evaluate_result(ids, name, args, result, outcome)
        except Exception as error:
            LOG.warning("AW Hermes result scope unavailable (%s)", type(error).__name__)
            return WITHHELD

    original_commit = tool_executor._commit_tool_result
    original_message = tool_executor.make_tool_result_message

    def commit(agent, messages, ref, function_result, **options):
        status = "blocked" if options["blocked"] else "error" if options["is_error"] else "ok"
        result = checked(agent, ref.task_id, ref.call_id, ref.name, ref.args, function_result, status)
        # The regular commit checks before spill. Its message constructor must not check twice.
        token = _batch.set(None)
        try:
            return original_commit(agent, messages, ref, result, **options)
        finally:
            _batch.reset(token)

    def message(name, content, tool_call_id, **options):
        batch = _batch.get()
        if batch is not None:
            # Only parse errors and skipped slots construct messages outside the regular
            # commit. Skipped slots carry disposition "none" and may emit post after append.
            status = "cancelled" if options.get("effect_disposition") == "none" else "error"
            content = checked(batch.agent, batch.task_id, tool_call_id, name, {}, content, status)
        return original_message(name, content, tool_call_id, **options)

    wrappers = {"_commit_tool_result": commit, "make_tool_result_message": message}
    for name in ("execute_tool_calls_sequential", "execute_tool_calls_concurrent"):
        wrappers[name] = scoped_batch(getattr(tool_executor, name))
    restores = [(tool_executor, name, getattr(tool_executor, name), wrapper)
                for name, wrapper in wrappers.items()]
    for module, name, _, wrapper in restores:
        setattr(module, name, wrapper)
    return restores


def payload(cwd, ids, name, args, result, outcome):
    return {"hook_event_name": "transform_tool_result", "cwd": cwd,
            "tool_name": name, "tool_input": args, "session_id": ids["session_id"],
            "extra": {**ids, **outcome, "result": result}}


def install_bound(resolve):
    def final(ids, name, args, result, outcome):
        binding = resolve(ids)
        if binding is None or not binding.final_result:
            return result
        return binding.evaluate(payload(binding.cwd, ids, name, args, result, outcome))
    return install(final)
