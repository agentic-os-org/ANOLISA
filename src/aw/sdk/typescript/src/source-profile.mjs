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

// A presenter adds implicit approval routes only to an SDK without a declared ask.
export function instanceCapabilities(options) {
  const capabilities = structuredClone(options.capabilities);
  const { onApprovalRequested } = options;
  if (onApprovalRequested !== undefined && typeof onApprovalRequested !== "function")
    throw new AwError("approval_presenter_required");
  const infer = onApprovalRequested && capabilities.adapter === "sdk" &&
    !Object.values(capabilities.events).some(effects => effects.includes("ask"));
  if (infer) capabilities.events["permission.request"] ??= ["observe", "block"];
  for (const [event, effects] of Object.entries(capabilities?.events ?? {})) {
    if (infer && ["tool.before", "permission.request"].includes(event) && !effects.includes("ask"))
      effects.push("ask");
    if (effects.includes("ask") && !onApprovalRequested) throw new AwError("approval_presenter_required");
  }
  return capabilities;
}

export function sourceCapabilities(
  events = DEFAULT_SOURCE_EVENTS,
  { onApprovalRequested, replaceInput = false, replaceResult = false, withholdResult = false } = {},
) {
  if (!Array.isArray(events)) throw new AwError("semantic_event_unavailable");
  const selected = [...new Set(events)];
  if (
    !selected.length ||
    selected.some(
      (event) =>
        typeof event !== "string" || !Object.hasOwn(SUPPORTED_EVENTS, event),
    )
  )
    throw new AwError("semantic_event_unavailable");
  if (
    onApprovalRequested &&
    selected.length === DEFAULT_SOURCE_EVENTS.length &&
    DEFAULT_SOURCE_EVENTS.every((event) => selected.includes(event))
  )
    selected.push("permission.request");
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
    const onError = Object.hasOwn(hook, "on_error") ? hook.on_error : "report";
    if (!["report", "block", "withhold_result"].includes(onError)) return false;
    for (const effect of ["ask", "block", "replace_input", "replace_result"]) {
      if (hook[effect] && !allowedEffects.includes(effect)) return false;
    }
    if (onError === "block" && !allowedEffects.includes("block")) return false;
    if (onError === "withhold_result") {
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

export function confirmToolOwners(routes, sources) {
  const owners = routes?.tool_owners;
  if (!owners || typeof owners !== "object" || Array.isArray(owners) || !Array.isArray(routes.hooks))
    throw new AwError("sdk_tool_source_incomplete");
  const phases = new Set(routes.hooks.map(h => h?.event).filter(
    event => event === "tool.before" || event === "tool.after",
  ));
  if (phases.size !== Object.keys(owners).length || [...phases].some(event =>
    !sources.some(s => s.source_id === owners[event] && Object.hasOwn(s.hooks, event))))
    throw new AwError("sdk_tool_source_incomplete");
  return Object.freeze({ ...owners });
}

// Semantic SDK callbacks use the same tool name for native and normalized selectors.
function names(selectors = ["*"]) {
  if (!Array.isArray(selectors) || selectors.some(s => typeof s !== "string"))
    throw new AwError("source_route_coverage_incomplete");
  return new Set(selectors.flatMap(s => s.startsWith("native:sdk:")
    ? [s.slice("native:sdk:".length)] : s.startsWith("native:") ? [] : [s]));
}

function addRoute(index, route) {
  const events = names(route.event_tools);
  const steps = names(route.step_tools);
  for (const name of events.has("*") ? steps : events)
    if (events.has("*") || steps.has("*") || steps.has(name)) index.add(name);
}

// Build once per acknowledged snapshot. A match opens the whole ordered phase.
export function toolRoutes(capabilities, routes, events) {
  const before = new Set(), after = new Set(), strict = new Set();
  const phases = new Set();
  for (const hook of routes.hooks) {
    if (!events.includes(hook.event)) throw new AwError("source_route_coverage_incomplete");
    if (!confirmSourceRoutes(capabilities, { hooks: [hook] }))
      throw new AwError("source_route_effect_unsupported");
    if (hook.event !== "tool.before" && hook.event !== "tool.after") continue;
    phases.add(hook.event);
    const index = hook.event === "tool.before" ? before : after;
    if (hook.shadow) addRoute(index, hook.shadow);
    if (hook.shadow?.only) continue;
    addRoute(index, hook);
    if (index === after && (hook.on_error === "withhold_result" || hook.protects_result === true ||
        (hook.replace_result && hook.assurance !== "best_effort"))) addRoute(strict, hook);
  }
  const selected = set => name => name === undefined ? set.size > 0 : set.has("*") || set.has(name);
  return {
    hooks: routes.hooks, count: routes.hooks.length, phases,
    before: selected(before), after: selected(after), strict: selected(strict),
  };
}

// A configured phase checks the selector locally even when no step matches.
export function skippedToolDecision(session, event, source) {
  if (session.fallback) return { decision: "continue", coverage: "unavailable" };
  const owners = session.toolOwners;
  const checked = session._tools?.phases.has(event) && (!owners || owners[event] === source);
  return { decision: "continue", coverage: checked ? "checked" : "not_configured" };
}
