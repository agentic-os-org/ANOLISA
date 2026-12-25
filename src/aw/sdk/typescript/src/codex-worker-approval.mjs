// The authenticated Responses gateway holds the complete item before publishing it.
// Native PreToolUse and app-server requests then identify the same single-use call.
import { once } from "node:events";
import { diagnostics } from "./transport.mjs";
import { checkedReplacement, enforcesTool, opensToolEvent } from "./source-helpers.mjs";
import { isAbsolute } from "node:path";
import { decodeJSON, record } from "./codex-worker-rpc.mjs";

const fail = () => { throw Error("Unverified Codex approval input"); };
const identity = id => typeof id === "string" && id.trim() && Buffer.byteLength(id) <= 512;
const commandFields = new Set(["cmd", "workdir", "yield_time_ms", "max_output_tokens",
  "justification", "sandbox_permissions"]);
const commands = "item/commandExecution/requestApproval";
const patches = "item/fileChange/requestApproval";

function snapshot(item, cwd) {
  if (!record(item) || Object.keys(item).some(key =>
    !["type", "id", "call_id", "name", "status", "arguments", "input", "namespace"].includes(key)) || !identity(item.call_id) || !isAbsolute(cwd) || item.namespace != null) fail();
  if (item.type === "custom_tool_call" && item.name === "apply_patch" && typeof item.input === "string" &&
      Buffer.byteLength(item.input) <= 1024 * 1024 && !Object.hasOwn(item, "arguments")) {
    // Freeform Responses tools carry text. This is Codex's native JSON Hook input.
    const input = { command: item.input };
    return { name: "apply_patch", command: item.input, input, raw: JSON.stringify(input) };
  }
  if (item.type !== "function_call" || item.name !== "exec_command" ||
      Object.hasOwn(item, "input") || typeof item.arguments !== "string" || Buffer.byteLength(item.arguments) > 1024 * 1024) fail();
  const input = decodeJSON(Buffer.from(item.arguments));
  if (!record(input) || Object.keys(input).some(key => !commandFields.has(key)) ||
      typeof input.cmd !== "string" || !input.cmd || input.cmd.includes("\0") ||
      (Object.hasOwn(input, "workdir") && input.workdir !== cwd) ||
      ["yield_time_ms", "max_output_tokens"].some(key => Object.hasOwn(input, key) &&
        (!Number.isSafeInteger(input[key]) || input[key] < 0)) ||
      (Object.hasOwn(input, "justification") && typeof input.justification !== "string") ||
      (Object.hasOwn(input, "sandbox_permissions") &&
        !["use_default", "require_escalated"].includes(input.sandbox_permissions))) fail();
  checkedReplacement(item.arguments, input, false);
  return { name: "Bash", command: input.cmd, input, raw: item.arguments };
}

async function evaluate(task, event, payload, signal) {
  const route = task.routes.events[event];
  if (!route || task.closed || task.connectionError) fail();
  let approved = false;
  const routes = task.routes.hooks.filter(hook => hook.event === event);
  if (!routes.length) fail();
  // Policy sees the complete model arguments. The observer needs the native callback.
  const hooks = event === "tool.before"
    ? routes.filter(hook => (hook.step === "$aw.observe") === (payload.hook_event_name === "PreToolUse"))
    : routes;
  if (event === "tool.before" && !opensToolEvent(hooks, payload.tool_name, "codex")) return "accept";
  const guarded = event !== "tool.before" || hooks.some(hook => enforcesTool(hook, payload.tool_name, "codex"));
  for (const hook of hooks) {
    let reply;
    try {
      reply = await task.invokeSemantic(hook, payload, signal);
    } catch (error) {
      if (guarded) throw error;
      diagnostics.write("AW Codex tool observation unavailable\n");
      return "accept";
    }
    if (event === "tool.before" && !enforcesTool(hook, payload.tool_name, "codex")) continue;
    if (reply.code === 2) {
      if (hook !== hooks.at(-1)) await task.closeEvent(hook, payload);
      return reply.reasonCode === "approval_cancelled" ? "cancel" : "decline";
    }
    if (reply.directive || reply.code !== 0) fail();
    approved ||= reply.approvalDecision === "allow_once";
  }
  return event === "permission.request" && !approved ? "decline" : "accept";
}

export function approvalGate(threads, cwd) {
  const active = (threadId, turnId) => {
    const thread = threads.get(threadId);
    if (!identity(turnId) || thread?.turnId !== turnId || !thread.active ||
        !thread.admission?.task || thread.abort.signal.aborted) fail();
    return thread;
  };

  async function gateToolCall(threadId, turnId, item) {
    const thread = threads.get(threadId);
    if (!identity(turnId) || !thread?.active || !thread.admission?.task) fail();
    const { signal } = thread.abort;
    // Snapshot the item before the first await. The gateway publishes the returned copy.
    const checked = structuredClone(item);
    const call = snapshot(checked, cwd);
    // Responses and stdio arrive independently. Only turn/started can bind the ID.
    if (thread.turnId === undefined) {
      await once(thread.started, "started", { signal: AbortSignal.any([signal, AbortSignal.timeout(5000)]) });
    }
    if (signal.aborted || active(threadId, turnId) !== thread) fail();
    const id = checked.call_id;
    if (thread.calls.has(id) || thread.calls.size >= 1024) fail();
    const payload = { session_id: threadId, turn_id: turnId, tool_use_id: id, cwd,
      tool_name: call.name, tool_input: call.input, raw_input_json: call.raw,
      hook_event_name: "ResponsesToolCall" };
    thread.calls.set(id, null);
    if (await evaluate(thread.admission.task, "tool.before", payload, signal) !== "accept") fail();
    if (signal.aborted || active(threadId, turnId) !== thread) fail();
    thread.calls.set(id, { payload, command: call.command, seen: false });
    return Object.freeze(checked);
  }

  async function preTool(payload) {
    const thread = active(payload.session_id, payload.turn_id);
    const { calls } = thread;
    const call = calls.get(payload.tool_use_id);
    if (call) calls.set(payload.tool_use_id, null);
    if (!call || call.seen || payload.tool_name !== call.payload.tool_name ||
        payload.cwd !== cwd || !record(payload.tool_input) || Object.keys(payload.tool_input).length !== 1 ||
        payload.tool_input.command !== call.command) fail();
    if (payload.hook_event_name !== "PreToolUse" ||
        await evaluate(thread.admission.task, "tool.before", payload, thread.abort.signal) !== "accept") fail();
    active(payload.session_id, payload.turn_id);
    call.seen = true;
    calls.set(payload.tool_use_id, call);
  }

  async function permission(method, params) {
    const thread = active(params.threadId, params.turnId);
    const call = thread.calls.get(params.itemId);
    if (!call?.seen) fail();
    // Consume before waiting. Retries, simultaneous callbacks and late replies confer no grant.
    thread.calls.set(params.itemId, null);
    const payload = { ...call.payload, hook_event_name: "RequestApproval" };
    if (params.reason != null) payload.reason = params.reason;
    if (method === commands && payload.tool_name === "Bash") {
      if (params.kind !== "command" || params.approvalId != null || params.environmentId !== "local" ||
          params.additionalPermissions != null || params.networkApprovalContext != null ||
          params.cwd !== cwd || typeof params.command !== "string" ||
          !params.availableDecisions?.includes("accept")) fail();
      payload.command = params.command;
    } else if (method !== patches || payload.tool_name !== "apply_patch" || params.grantRoot != null) fail();
    const decision = await evaluate(thread.admission.task, "permission.request", payload, thread.abort.signal);
    active(params.threadId, params.turnId);
    return decision;
  }
  return { gateToolCall, preTool, permission };
}

export const isApproval = method => method === commands || method === patches;
