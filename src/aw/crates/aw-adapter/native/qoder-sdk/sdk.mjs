/** Public Qoder Hooks use the canonical payload and effect adapters. */
import { randomUUID } from "node:crypto";
import { acceptsToolReply, callbackFailure, enforcesTool, eventHooks, protectsResult, requiresBefore, resultInputJson } from "../shared/tool-hooks.mjs";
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
      [hook.event_tools, hook.step_tools, hook.delivery_tools, hook.shadow?.event_tools, hook.shadow?.step_tools]
        .some(tools => tools !== undefined && (!Array.isArray(tools) || !tools.length ||
          tools.some(tool => typeof tool !== "string" || !tool))) ||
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

// Match semantic aliases from sdk_tools/native.rs while retaining the native name for qualified selectors.
const aliases = new Map([
  ["Bash", "bash"], ["Read", "file_read"], ["Write", "file_write"], ["Edit", "file_write"],
]);

function protectsOutput(snapshot, tool) {
  return snapshot.hooks.some(hook =>
    protectsResult(hook, tool, "qoder-sdk", undefined, aliases.get(tool) ?? tool));
}

function unavailable(controller, snapshot, name, tool, error) {
  const decision = unavailableDecision(snapshot, name, tool);
  if (Object.keys(decision).length && !controller.failure) {
    controller.failure = error ?? new Error("AW callback unavailable");
    process.stderr.write(`AW callback unavailable at ${name}\n`);
  }
  return decision;
}

function unavailableDecision(snapshot, name, tool) {
  if (name === "SessionStart") return {};
  if (name === "UserPromptSubmit") {
    const checks = snapshot?.hooks.filter(hook => hook.event === "input.submit");
    if (snapshot?.nativeFallback || (checks?.length && checks.every(hook => hook.assurance === "best_effort")))
      return {};
    return { decision: "block", reason: "AW input check failed" };
  }
  const protectedResult = !snapshot || protectsOutput(snapshot, tool);
  if (name === "PreToolUse") {
    const blocked = !snapshot || snapshot.hooks.some(hook => !hook.assurance &&
      protectsResult(hook, tool, "qoder-sdk", undefined, aliases.get(tool) ?? tool)) || snapshot.hooks.some(
      (hook) => requiresBefore(hook, tool, "qoder-sdk", aliases.get(tool) ?? tool),
    );
    return blocked ? deny("AW tool check failed") : {};
  }
  if (!protectedResult) return {};
  // A returned failure takes a block reason instead of updatedToolOutput.
  if (name === "PostToolUseFailure")
    return { decision: "block", reason: "AW result check failed" };
  return { hookSpecificOutput: {
    hookEventName: "PostToolUse",
    updatedToolOutput: "AW could not check the tool output. The tool already ran. Its result was withheld.",
  } };
}

// A peer Hook may propose new arguments after AW checked the original call.
function guardInput(task, callback) {
  return async (input, id, context) => {
    const tool = input.tool_name;
    const normalized = aliases.get(tool) ?? tool;
    const governs = snapshot => !snapshot || snapshot.hooks.some(hook =>
      hook.event === "tool.before" && hook.assurance !== "best_effort" &&
      enforcesTool(hook, tool, "qoder-sdk", normalized));
    if (!governs(task.routes)) return callback(input, id, context);
    const result = await callback(structuredClone(input), id, context);
    if (result?.hookSpecificOutput?.updatedInput === undefined) return result;
    let routes = task.routes;
    if (task.prepareAttached) {
      try { routes = await task.prepareAttached(context?.signal); }
      catch {
        context?.signal?.throwIfAborted();
        task.controller?.signal.throwIfAborted();
        routes = undefined;
      }
    }
    if (governs(routes ?? task.startupRoutes))
      return deny("Tool argument rewriting is unsupported with AW");
    return result;
  };
}

/** Prepare options before native Query creation; bind the returned Query immediately. */
export function qoderOptions(task, options = {}) {
  if (options[Symbol.for("aw.sdk.hooks")])
    throw new Error("AW Hooks already installed");
  const guardRewrites = task.routes.hooks.some(hook =>
    hook.event === "tool.before" && hook.assurance !== "best_effort") ||
    (task.fallback && !task.acknowledged && !task.startupRoutes);
  const hooks = Object.fromEntries(
    Object.entries(options.hooks ?? {}).map(([event, groups]) => [
      event,
      groups.map(group => ({ ...group, hooks: event === "PreToolUse" && guardRewrites
        ? group.hooks.map(callback => guardInput(task, callback)) : [...group.hooks] })),
    ]),
  );
  const controller = { query: undefined, failure: undefined };
  const skill = task.routes.hooks.some((hook) => hook.skill_check);
  // A detached low-level Task has no installed routes. Guard the boundaries
  // its host advertised instead of silently omitting all callbacks.
  const unknownEvents = task.fallback && !task.acknowledged && !task.startupRoutes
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
        !(event === "tool.before" && (task.routes.hooks.some(hook => hook.event === "tool.after" && !hook.assurance) || unknownEvents?.["tool.after"]))) continue;
    const callback = (name) => async (input, id, context = {}) => {
      const signal = context.signal;
      const checkCancellation = () => {
        signal?.throwIfAborted();
        task.controller?.signal.throwIfAborted();
        task.signal?.throwIfAborted();
      };
      checkCancellation();
      if (event === "session.start" && input?.source === "compact") return {};
      let payload, snapshot, started, tool;
      try {
        let routesForTask;
        if (task.prepareAttached) {
          try {
            routesForTask = await task.prepareAttached(signal);
          } catch (error) {
            checkCancellation();
            // Keep deployment errors visible to the installer and out of model feedback.
            return unavailable(controller, task.attachedRoutes ?? task.startupRoutes, name, input?.tool_name, error);
          }
        } else {
          await task.prepare?.(signal);
          routesForTask = unknownEvents ? undefined : task.routes;
        }
        if (!routesForTask && task.startupRoutes)
          return unavailable(controller, task.attachedRoutes ?? task.startupRoutes, name, input?.tool_name);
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
        if (event === "tool.before" || event === "tool.after") {
          tool = input.tool_name;
          if (typeof tool !== "string" || !tool.trim() || Buffer.byteLength(tool) > 512)
            throw new Error("invalid_tool_name");
          if (skill && controller.query) noteSkillRead(input, controller.query);
        }
        snapshot = routesForTask;
        const normalized = aliases.get(tool) ?? tool;
        const routes = eventHooks(snapshot.hooks, event, tool, "qoder-sdk", normalized);
        // A Worker can rethrow tool errors outside Post. Keep its local guard on loss.
        if (!routes.length && (event !== "tool.before" || !snapshot.hooks.some(hook => !hook.assurance &&
            protectsResult(hook, tool, "qoder-sdk", undefined, normalized)))) return {};
        if (!available()) return unavailable(controller, snapshot, name, tool);
        if (!routes.length) return {};
        payload = structuredClone(input);
        if (payload.hook_event_name !== name || (tool &&
            (payload.tool_name !== tool || (id !== undefined && payload.tool_use_id !== id)))) {
          snapshot = undefined;
          throw new Error("native_tool_identity_mismatch");
        }
        if (event === "tool.after" && payload.tool_input !== undefined) {
          const encoded = JSON.stringify(payload.tool_input);
          if (resultInputJson(encoded, routes) !== encoded) {
            const compact = { aw_input_omitted: true };
            if (tool === "Bash" && name === "PostToolUseFailure") {
              for (const key of ["pty", "run_in_background"]) {
                if (typeof payload.tool_input[key] === "boolean") compact[key] = payload.tool_input[key];
              }
            }
            payload.tool_input = compact;
          }
        }
        if (event === "input.submit") payload.aw_turn_id = randomUUID();
        let response = {};
        const verify = skill
          ? await resolveSkill(payload, options, controller.query, signal)
          : undefined;
        for (const hook of routes) {
          started ??= hook;
          const result = await invoke({ scope: task }, hook, payload, signal);
          checkCancellation();
          if (tool && !acceptsToolReply(hook, tool, "qoder-sdk", normalized)) continue;
          if (result.decision === "block") {
            if (event !== "tool.after") return result;
            response = result;
          }
          if (result.hookSpecificOutput?.permissionDecision === "deny") return result;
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
      } catch (error) {
        if (started) {
          try {
            await task.abortEvent(started, payload);
          } catch {
            // Cleanup failure cannot substitute a native decision or cancellation.
          }
        }
        checkCancellation();
        // On a malformed native frame the tool identity is unknown. Only a
        // wholly optional event can safely pass through without that identity.
        const frozen = task.attachedRoutes ?? task.startupRoutes ?? task.routes;
        const optional = frozen?.hooks.filter(hook => hook.event === event);
        if (!snapshot && optional?.length && optional.every(hook => hook.assurance === "best_effort"))
          snapshot = frozen;
        const decision = unavailable(controller, snapshot, name, tool);
        if (started && !Object.keys(decision).length)
          process.stderr.write(`AW callback failed at ${name}: ${callbackFailure(error)}\n`);
        return decision;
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
