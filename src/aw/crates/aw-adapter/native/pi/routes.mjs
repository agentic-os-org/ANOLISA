/** Validate the callback routes installed at a Pi session boundary. */
export function validateRoutes(config) {
  if (!Array.isArray(config.hooks))
    throw new Error("AW hooks must be an array");
  for (const hook of config.hooks) {
    if (
      !["compact.before", "model.before_request", "session.start", "input.submit", "tool.before", "tool.after", "turn.stop", "session.end"].includes(hook.event) ||
      typeof hook.step !== "string" ||
      !hook.step ||
      !["report", "block", "withhold_result"].includes(hook.on_error) ||
      (hook.on_error === "withhold_result" && hook.event !== "tool.after") ||
      [hook.event_tools, hook.step_tools].some(selectors => selectors !== undefined &&
        (!Array.isArray(selectors) || !selectors.length || selectors.some(s => typeof s !== "string"))) ||
      (hook.replace_result !== undefined && hook.replace_result !==
        (hook.event === "tool.after" && hook.step === config.replacement_step)) ||
      (hook.post_permission !== undefined && typeof hook.post_permission !== "boolean") ||
      (hook.post_permission === true && (hook.event !== "tool.before" || hook.replace_input !== true)) ||
      !Number.isInteger(hook.budget_ms) ||
      hook.budget_ms < 1 ||
      hook.budget_ms > 55000
    ) {
      throw new Error("Invalid AW Pi hook route");
    }
  }
  const after = config.hooks.filter((hook) => hook.event === "tool.after");
  if (
    config.replacement_step != null &&
    (typeof config.replacement_step !== "string" ||
      !config.replacement_step ||
      after.at(-1)?.step !== config.replacement_step)
  )
    throw new Error(
      "Pi replacement step must be the last configured after step",
    );
  return config;
}
