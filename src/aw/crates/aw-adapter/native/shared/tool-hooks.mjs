/** Pi and DeepSeek preserve the native name as the normalized tool name. */
export function matchesTool(selectors, name, adapter) {
  return selectors?.some(selector => selector.startsWith("native:")
    ? selector === `native:${adapter}:${name}` || selector === `native:${adapter}:*`
    : selector === "*" || selector === name);
}

export function selectsTool(hook, name, adapter) {
  return (!hook.event_tools || matchesTool(hook.event_tools, name, adapter)) &&
    (!hook.step_tools || matchesTool(hook.step_tools, name, adapter));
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
