/** Required Post failures close the native Query before any callback result is released. */
import { diagnostics } from "./transport.mjs";
import { invoke } from "./callback.mjs";
import { isDeepStrictEqual } from "node:util";
import { acceptsToolReply, callbackFailure, enforcesTool, eventHooks, protectsResult } from "./tool-hooks.mjs";

// The Qoder reply serializes the whole projected value. Accept a change to
// exactly one text slot, retaining the original RPC framing and all metadata.
function replaceText(result, encoded) {
  const candidate = JSON.parse(encoded);
  const text = candidate?.content?.[0]?.text;
  if (typeof text !== "string" || !text) throw new Error("invalid_mcp_replacement");
  candidate.content[0].text = result.content[0].text;
  if (!isDeepStrictEqual(candidate, result)) throw new Error("invalid_mcp_replacement");
  result.content[0].text = text;
}

/** Keep observation on the full RPC response. Project only a selected MCP writer. */
export async function postMcp(resident, payload, envelope, signal) {
  const tool = payload.tool_name;
  const hooks = eventHooks(resident.config.hooks, "tool.after", tool, "qoder-sdk");
  if (!hooks.length) return;
  const writer = hooks.find(hook => hook.replace_result && acceptsToolReply(hook, tool, "qoder-sdk"));
  const strictWriter = hooks.some(hook => hook.protects_result && protectsResult(hook, tool, "qoder-sdk"));
  const result = envelope?.result;
  const slot = writer && !envelope?.error && Array.isArray(result?.content) &&
    result.content.length === 1 && result.content[0]?.type === "text" &&
    typeof result.content[0].text === "string" && !Object.hasOwn(result, "structuredContent");
  const post = { ...payload, hook_event_name: "PostToolUse",
    tool_response: structuredClone(slot ? result : envelope) };
  for (const hook of hooks) {
    signal?.throwIfAborted();
    resident.scope.checkExecution(payload.aw_mcp_context.generation);
    let reason;
    try {
      const reply = await invoke({ scope: resident.scope }, hook, structuredClone(post), signal);
      if (hook !== writer) continue;
      if (slot && !reply.aw_unprojected) {
        const encoded = reply.hookSpecificOutput?.updatedToolOutput;
        if (encoded !== undefined) replaceText(result, encoded);
        continue;
      }
      reason = slot ? "missing_result_projection" : "unsupported_result_slot";
    } catch (error) {
      signal?.throwIfAborted();
      reason = hook === writer && !slot ? "unsupported_result_slot" : callbackFailure(error);
    }
    diagnostics.write(`AW MCP tool.after failed: ${reason}\n`);
    if ((strictWriter && hook === writer) || protectsResult(hook, tool, "qoder-sdk") ||
        (hook.on_error === "withhold_result" && enforcesTool(hook, tool, "qoder-sdk")))
      await resident.withhold(new Error("AW MCP result withheld"));
  }
}

export async function postTools(resident, payload, signal) {
  let replacement = {};
  for (const hook of resident.config.hooks.filter(hook => hook.event === "tool.after")) {
    try {
      const result = await invoke({ ...resident.config, scope: resident.scope }, hook, payload, signal);
      if (result.hookSpecificOutput || result.decision === "block") replacement = result;
    } catch (error) {
      diagnostics.write(`AW tool.after/${hook.step} failed: ${error.message}; on_error=${hook.on_error}\n`);
      if (hook.on_error === "withhold_result") await resident.withhold(error);
    }
  }
  return replacement;
}
