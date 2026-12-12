/** Capability declarations for application-owned semantic Hooks. */
import { AwError } from "./transport.mjs";

export const SOURCE_PROTOCOL = "aw-hook-source/v1";
export const DEFAULT_SOURCE_EVENTS = Object.freeze([
  "input.submit",
  "tool.before",
  "tool.after",
]);
const SUPPORTED_EVENTS = Object.freeze({
  "compact.before": ["observe"],
  "session.start": ["observe"],
  "turn.stop": ["observe", "block"],
  "session.end": ["observe"],
  "model.before_request": ["observe", "block"],
  "input.submit": ["observe", "block"],
  "permission.request": ["observe", "block"],
  "tool.before": ["observe", "block"],
  "tool.after": ["observe"],
});

export function sourceCapabilities(
  events = DEFAULT_SOURCE_EVENTS,
  { onApprovalRequested, replaceInput = false, replaceResult = false, withholdResult = false } = {},
) {
  if (!Array.isArray(events)) throw new AwError("semantic_event_unavailable");
  const selected = [...new Set(events)];
  if (events === DEFAULT_SOURCE_EVENTS && onApprovalRequested) selected.push("permission.request");
  if (
    !selected.length ||
    selected.some(
      (event) =>
        typeof event !== "string" || !Object.hasOwn(SUPPORTED_EVENTS, event),
    )
  )
    throw new AwError("semantic_event_unavailable");
  if (replaceInput && !selected.includes("tool.before"))
    throw new AwError("semantic_event_unavailable");
  if ((replaceResult || withholdResult) && !selected.includes("tool.after"))
    throw new AwError("semantic_event_unavailable");
  const declared = Object.fromEntries(
    selected.map((event) => [event, [...SUPPORTED_EVENTS[event]]]),
  );
  if (onApprovalRequested) {
    for (const event of ["permission.request", "tool.before"]) if (declared[event]) declared[event].push("ask");
  }
  if (replaceInput) declared["tool.before"].push("replace_input");
  if (replaceResult) declared["tool.after"].push("replace_result");
  const caps = {
    adapter: "sdk",
    version: SOURCE_PROTOCOL,
    entrypoint: "application",
    events: declared,
  };
  if (withholdResult)
    caps.failure_actions = { "tool.after": ["withhold_result"] };
  return caps;
}

export function confirmSourceRoutes(capabilities, routes) {
  const events = capabilities?.events;
  const failureActions = capabilities?.failure_actions ?? {};
  const hooks = routes?.hooks;
  if (
    !events ||
    typeof events !== "object" ||
    !failureActions ||
    typeof failureActions !== "object" ||
    !Array.isArray(hooks)
  )
    return false;
  return hooks.every((hook) => {
    if (!hook || typeof hook !== "object" || hook.skill_check) return false;
    if (!Object.hasOwn(events, hook.event)) return false;
    const allowedEffects = Array.isArray(events[hook.event])
      ? events[hook.event]
      : [];
    if (hook.on_error === "block" && !allowedEffects.includes("block"))
      return false;
    if (hook.replace_input && !allowedEffects.includes("replace_input"))
      return false;
    if (hook.replace_result && !allowedEffects.includes("replace_result"))
      return false;
    if (hook.on_error === "withhold_result") {
      const allowedActions = Array.isArray(failureActions[hook.event])
        ? failureActions[hook.event]
        : [];
      if (!allowedActions.includes("withhold_result")) return false;
    }
    return true;
  });
}

/** The application supplies the native surface. The SDK wrapper covers the declared tool slots. */
export function toolSources(capabilities, native) {
  const hooks = {};
  for (const event of ["tool.before", "tool.after"]) {
    const effects = capabilities.events[event];
    if (!effects) continue;
    hooks[event] = {
      mode: "control",
      effects,
      failure_actions: capabilities.failure_actions?.[event] ?? [],
    };
  }
  const document = (kind, hooks) => ({
    version: "aw-source-capability/v1alpha1",
    source_id: kind,
    kind,
    adapter: capabilities.adapter,
    contract: capabilities.version,
    entrypoint: capabilities.entrypoint,
    hooks,
  });
  return [document("native", structuredClone(native)), document("js", hooks)];
}
