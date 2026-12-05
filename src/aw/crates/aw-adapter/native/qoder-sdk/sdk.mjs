/** Public Qoder Hooks use the canonical payload and effect adapters. */
import { randomUUID } from "node:crypto";
import { invoke, callbackTimeoutMs } from "./callback.mjs";
import { bindSkillQuery, noteSkillRead, resolveSkill } from "./skills.mjs";

export const qoderProfile = Object.freeze({
  adapter: "qoder-sdk",
  version: "public-hooks/v1",
  entrypoint: "sdk-worker",
});

export function qoderCapabilities(inputEnabled, sessionStartEnabled = false) {
  return {
    ...qoderProfile,
    events: {
      ...(sessionStartEnabled ? { "session.start": ["observe"] } : {}),
      ...(inputEnabled ? { "input.submit": ["observe", "block"] } : {}),
      "tool.before": ["observe", "block"],
      "tool.after": ["observe", "replace_result"],
    },
  };
}

const boundaries = {
  "session.start": ["SessionStart"],
  "input.submit": ["UserPromptSubmit"],
  "tool.before": ["PreToolUse"],
  "tool.after": ["PostToolUse", "PostToolUseFailure"],
};
const allEvents = Object.keys(boundaries);

function validRoutes(routes, events, skill) {
  if (!Array.isArray(routes?.hooks) || !routes.events) return false;
  for (const [name, route] of Object.entries(routes.events))
    if (
      !events.includes(name) ||
      (name !== "tool.after" && route?.replacement_step != null)
    )
      return false;
  for (const hook of routes.hooks) {
    const canBlock = hook?.event === "tool.before" || hook?.event === "input.submit";
    if (
      !hook ||
      !events.includes(hook.event) ||
      (hook.skill_check && !skill) ||
      hook.replace_input ||
      (hook.on_error !== "report" && !(canBlock && hook.on_error === "block")) ||
      (hook.replace_result !== undefined &&
        typeof hook.replace_result !== "boolean") ||
      (hook.replace_result && hook.event !== "tool.after")
    )
      return false;
  }
  const post = routes.hooks.filter((hook) => hook.event === "tool.after");
  const event = routes.events["tool.after"];
  if (!event) return post.length === 0;
  const steps = new Set(post.map((hook) => hook.step));
  if (
    !event.steps ||
    !post.length ||
    post.length !== steps.size ||
    Object.keys(event.steps).length !== steps.size ||
    post.some(
      (hook) =>
        typeof hook.step !== "string" ||
        !Object.hasOwn(event.steps, hook.step) ||
        event.steps[hook.step] !== hook.on_error,
    )
  )
    return false;
  const replacements = post.filter((hook) => hook.replace_result);
  return event.replacement_step == null
    ? replacements.length === 0
    : replacements.length === 1 &&
        replacements[0] === post.at(-1) &&
        replacements[0].step === event.replacement_step;
}

/** Confirm that public callbacks can install the negotiated routes. */
export function qoderInstallRoutes(routes, inputEnabled, sessionStartEnabled = false) {
  return validRoutes(
    routes,
    Object.keys(qoderCapabilities(inputEnabled, sessionStartEnabled).events),
    false,
  );
}

const deny = (reason) => ({
  hookSpecificOutput: {
    hookEventName: "PreToolUse",
    permissionDecision: "deny",
    permissionDecisionReason: reason,
  },
});

// Mirror sdk_tools/native.rs only when the Service cannot deliver a decision.
// Missing selectors from older Services conservatively match every tool.
const aliases = new Map([
  ["Bash", "bash"], ["Read", "file_read"], ["Write", "file_write"], ["Edit", "file_write"],
]);
function selected(hook, name) {
  if (typeof name !== "string" || !name) return true;
  const matches = (tools) => !Array.isArray(tools) || tools.some((tool) =>
    tool === "*" || tool === (aliases.get(name) ?? name) ||
    tool === "native:qoder-sdk:*" || tool === `native:qoder-sdk:${name}`);
  return matches(hook.event_tools) && matches(hook.step_tools);
}

function unavailable(controller, snapshot, name, tool) {
  if (!controller.failure) {
    controller.failure = new Error("AW callback unavailable");
    process.stderr.write(`AW callback unavailable at ${name}\n`);
  }
  if (name === "SessionStart") return {};
  if (name === "UserPromptSubmit")
    return { decision: "block", reason: "AW input check failed" };
  const protectedResult = !snapshot || snapshot.hooks.some(
    (hook) => hook.replace_result && selected(hook, tool),
  );
  if (name === "PreToolUse") {
    const blocked = protectedResult || snapshot.hooks.some(
      (hook) => hook.event === "tool.before" && hook.on_error === "block" && selected(hook, tool),
    );
    return blocked ? deny("AW tool check failed") : {};
  }
  if (!protectedResult) return {};
  // Only successful Post callbacks have a whole-result replacement slot.
  if (name === "PostToolUseFailure")
    return { decision: "block", reason: "AW result check failed" };
  return { hookSpecificOutput: {
    hookEventName: "PostToolUse",
    updatedToolOutput: "AW could not check the tool output. The tool already ran. Its result was withheld.",
  } };
}

/** Prepare options before native Query creation; bind the returned Query immediately. */
export function qoderOptions(task, options = {}) {
  if (options[Symbol.for("aw.sdk.hooks")])
    throw new Error("AW Hooks already installed");
  const hooks = Object.fromEntries(
    Object.entries(options.hooks ?? {}).map(([event, groups]) => [
      event,
      groups.map((group) => ({ ...group, hooks: [...group.hooks] })),
    ]),
  );
  const controller = { query: undefined, failure: undefined };
  const skill = task.routes.hooks.some((hook) => hook.skill_check);
  // A detached low-level Task has no installed routes. Guard the boundaries
  // its host advertised instead of silently omitting all callbacks.
  const unknownEvents = task.fallback && !task.acknowledged
    ? task.instance?.options.capabilities.events
    : undefined;
  const installsPost = task.routes.hooks.some(
    (hook) => hook.event === "tool.after",
  );
  const available = () => task.attached ?? !(
    task.fallback || task.connectionError || task.closed || task.closing
  );
  if (!task.prepare && !validRoutes(task.routes, allEvents, skill))
    throw new Error("invalid_qoder_sdk_routes");
  for (const [event, names] of Object.entries(boundaries)) {
    const subscribed = task.routes.hooks.filter((hook) => hook.event === event);
    if (!subscribed.length && !unknownEvents?.[event] &&
        !(event === "tool.before" && (installsPost || unknownEvents?.["tool.after"]))) continue;
    const callback = (name) => async (input, id, context = {}) => {
      const signal = context.signal;
      const checkCancellation = () => {
        signal?.throwIfAborted();
        task.controller?.signal.throwIfAborted();
        task.signal?.throwIfAborted();
      };
      checkCancellation();
      if (event === "session.start" && input?.source === "compact") return {};
      let payload, snapshot, started;
      try {
        let routesForTask;
        if (task.prepareAttached) {
          routesForTask = await task.prepareAttached(signal);
        } else {
          await task.prepare?.(signal);
          routesForTask = unknownEvents ? undefined : task.routes;
        }
        if (
          !validRoutes(routesForTask, allEvents, skill) ||
          (!installsPost && routesForTask.events["tool.after"]?.replacement_step != null)
        )
          throw new Error("invalid_qoder_sdk_routes");
        if (input?.hook_event_name !== name)
          throw new Error("native_hook_event_mismatch");
        if (
          id !== undefined &&
          (event === "tool.before" || event === "tool.after") &&
          id !== input.tool_use_id
        )
          throw new Error("native_tool_identity_mismatch");
        snapshot = routesForTask;
        if (!available()) return unavailable(controller, snapshot, name, input.tool_name);
        const routes = snapshot.hooks.filter((hook) => hook.event === event);
        payload = structuredClone(input);
        if (event === "input.submit") payload.aw_turn_id = randomUUID();
        if (controller.query) noteSkillRead(payload, controller.query);
        let response = {};
        const verify = skill
          ? await resolveSkill(payload, options, controller.query, signal)
          : undefined;
        for (const hook of routes) {
          started ??= hook;
          const result = await invoke({ scope: task }, hook, payload, signal);
          checkCancellation();
          if (
            result.decision === "block" ||
            result.hookSpecificOutput?.permissionDecision === "deny"
          )
            return result;
          if (result.hookSpecificOutput) {
            if (
              event !== "tool.after" ||
              !result.hookSpecificOutput.updatedToolOutput
            )
              throw new Error("unsupported_qoder_sdk_directive");
            response = result;
          }
        }
        if (available()) await verify?.();
        checkCancellation();
        return available() ? response : unavailable(controller, snapshot, name, payload.tool_name);
      } catch {
        if (started) {
          try {
            await task.abortEvent(started, payload);
          } catch {
            // Cleanup failure cannot substitute a native decision or cancellation.
          }
        }
        checkCancellation();
        return unavailable(controller, snapshot, name, payload?.tool_name ?? input?.tool_name);
      }
    };
    for (const name of names)
      (hooks[name] ??= []).push({
        matcher: "*",
        hooks: [callback(name)],
        timeout:
          subscribed.reduce((ms, hook) => ms + callbackTimeoutMs(hook), 1000) /
          1000,
      });
  }
  const result = { ...options, hooks };
  Object.defineProperty(result, Symbol.for("aw.sdk.hooks"), { value: true });
  return {
    options: result,
    bind(query) {
      controller.query = bindSkillQuery(query, skill);
      return query;
    },
    get failure() {
      return controller.failure;
    },
  };
}
