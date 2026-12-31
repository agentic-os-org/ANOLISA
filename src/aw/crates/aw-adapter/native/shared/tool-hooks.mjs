/** Reserve room for native and normalized copies in the one-MiB callback frame. */
export function resultInputJson(encoded, routes) {
  if (encoded && routes.length && routes.every(hook => hook.optional_tool_input) &&
      Buffer.byteLength(encoded) > 256 * 1024)
    return '{"aw_input_omitted":true}';
  return encoded;
}

/** Qualified selectors use native names even when an adapter normalizes aliases. */
export function matchesTool(selectors, name, adapter, normalized = name) {
  return selectors?.some(selector => selector.startsWith("native:")
    ? selector === `native:${adapter}:${name}` || selector === `native:${adapter}:*`
    : selector === "*" || selector === normalized);
}

export function selectsTool(hook, name, adapter, normalized = name) {
  return (!hook.event_tools || matchesTool(hook.event_tools, name, adapter, normalized)) &&
    (!hook.step_tools || matchesTool(hook.step_tools, name, adapter, normalized));
}

/** Observation can open an event but never authorizes a refusal or replacement. */
export function enforcesTool(hook, name, adapter, normalized = name) {
  return hook.step !== "$aw.observe" && !hook.shadow?.only &&
    selectsTool(hook, name, adapter, normalized);
}

/** The final reply may carry a replacement from an earlier matching writer. */
export function acceptsToolReply(hook, name, adapter, normalized = name) {
  const route = hook.replace_result && hook.delivery_tools
    ? { ...hook, step_tools: hook.delivery_tools } : hook;
  return enforcesTool(route, name, adapter, normalized);
}

/** Only mandatory checks need a local refusal when the Service cannot decide. */
export function requiresBefore(hook, name, adapter, normalized = name) {
  return hook.event === "tool.before" &&
    (hook.on_error === "block" || hook.ask || hook.replace_input || hook.skill_check) &&
    enforcesTool(hook, name, adapter, normalized);
}

/** Protect only the selected result, including replacement steps configured to report errors. */
export function protectsResult(hook, name, adapter, replacementStep, normalized = name) {
  return hook.event === "tool.after" && (hook.protects_result === true ||
    (hook.assurance !== "best_effort" &&
      (hook.on_error === "withhold_result" || hook.replace_result ||
        (replacementStep != null && hook.step === replacementStep)))) &&
    enforcesTool(hook, name, adapter, normalized);
}

/** Select the whole ordered event. The Service owns individual step dispatch. */
export function opensToolEvent(hooks, name, adapter, normalized = name) {
  return hooks.some(hook =>
    (!hook.shadow?.only && selectsTool(hook, name, adapter, normalized)) ||
    (hook.shadow && selectsTool(hook.shadow, name, adapter, normalized)));
}

/** Keep the Service's ordered steps together, including the final delivery callback. */
export function eventHooks(hooks, event, name, adapter, normalized = name) {
  const ordered = hooks.filter(hook => hook.event === event);
  if ((event === "tool.before" || event === "tool.after") &&
      !opensToolEvent(ordered, name, adapter, normalized)) return [];
  return ordered;
}

// Exceptions may contain tool data, paths or credentials. Emit only fixed
// categories, including when a third-party exception has a throwing getter.
export function callbackFailure(error) {
  try {
    const message = error?.message;
    if (typeof message !== "string") return "unknown";
    if (/^callback_exit_(?:[0-9]+|null)$/.test(message)) return "child_exit";
    switch (message) {
      case "callback_timeout": return "timeout";
      case "callback_aborted": return "cancelled";
      case "event_size_limit":
      case "native_input_limit": return "input_limit";
      case "callback_stdout_limit":
      case "callback_stderr_limit": return "output_limit";
    }
    if (/^(invalid_|unsupported_pi_|unauthorized_|(?:pi_)?replacement_changed_)/.test(message))
      return "invalid_reply";
    if (error instanceof SyntaxError) return "invalid_json";
    if (["ENOENT", "EACCES", "EPIPE", "ECONNRESET"].includes(error.code)) return "transport";
  } catch { /* Diagnostics must never change the callback decision. */ }
  return "unknown";
}
