/** Bind the model's raw Bash arguments to the two held Worker callbacks. */
import { checkNativeApprovalInput } from "../../../typescript/src/client.mjs";
import { statSync } from "node:fs";
import { once } from "node:events";
import { isDeepStrictEqual } from "node:util";

const invalid = () => new Error("Qoder Bash approval snapshot unavailable or changed");
const deny = message => ({ hookSpecificOutput: {
  hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: message,
} });

export function bashSnapshot(raw, input) {
  if (typeof raw !== "string" || Buffer.byteLength(raw) > 1024 * 1024 ||
      typeof input?.command !== "string" || input.run_in_background ||
      input.pty || Object.hasOwn(input, "dir_path")) throw invalid();
  checkNativeApprovalInput(raw, input, true);
  return structuredClone(input);
}

function permissions(context) {
  const values = {};
  for (const key of ["blockedPath", "permissionKind", "suggestions", "permissionOptions", "details"]) {
    const field = context[key];
    if (field === undefined) continue;
    const items = Array.isArray(field) ? field : [field];
    if (items.length) values[key] = items.map(item => typeof item === "string" ? item : JSON.stringify(item));
  }
  return { ...(context.decisionReason && { reason: context.decisionReason }),
    ...(Object.keys(values).length && { requested_permissions: values }) };
}

export function bashApprovals(task, cwd, querySignal, nativeAuthorize) {
  const directory = statSync(cwd, { bigint: true });
  function verifyDirectory() {
    const current = statSync(cwd, { bigint: true });
    if (!current.isDirectory() || directory.dev !== current.dev || directory.ino !== current.ino)
      throw invalid();
  }
  let call, session, index;
  const signalFor = signal => AbortSignal.any([querySignal, signal]);
  function record(message) {
    if (message.type === "user" && call && message.session_id === session &&
        message.message?.content?.some(block => block.type === "tool_result" && block.tool_use_id === call.id)) {
      call.phase = "finished";
      return;
    }
    if (message.type !== "stream_event" || message.parent_tool_use_id != null) return;
    const e = message.event;
    if (typeof message.session_id !== "string" || !message.session_id ||
        (session && session !== message.session_id)) throw invalid();
    session = message.session_id;
    // Bash retains cd across calls while the public Hook keeps reporting the
    // original Query cwd. Only the first invocation has an attested directory.
    if (!call && e.type === "content_block_start" && e.content_block.type === "tool_use") {
      const { id, name } = e.content_block;
      if (!id || name !== "Bash" || !Number.isInteger(e.index)) throw invalid();
      call = { id, raw: "", size: 0, phase: "new", producer: new EventTarget() };
      index = e.index;
    }
    if (!call || call.produced || e.index !== index) return;
    if (e.type === "content_block_delta") {
      if (e.delta.type !== "input_json_delta" || typeof e.delta.partial_json !== "string") throw invalid();
      call.size += Buffer.byteLength(e.delta.partial_json);
      if (call.size > 1024 * 1024) throw invalid();
      call.raw += e.delta.partial_json;
    }
    if (e.type === "content_block_stop") {
      call.produced = true;
      call.producer.dispatchEvent(new Event("end"));
    }
  }

  async function run(event, call, signal, verify, extra = {}) {
    const payload = { hook_event_name: event === "tool.before" ? "PreToolUse" : "PermissionRequest",
      tool_name: "Bash", tool_use_id: call.id, session_id: session, cwd,
      // Serialize the Worker's held integers, even when the shortest JSON
      // spelling rounds the final digits. Service checks binary64 fractions.
      tool_input: JSON.parse(JSON.stringify(call.input), (_key, value) =>
        Number.isInteger(value) && !Number.isSafeInteger(value) ? JSON.rawJSON(String(BigInt(value))) : value),
      raw_input_json: call.raw, ...extra };
    let replacement;
    for (const hook of task.routes.hooks.filter(h => h.event === event)) {
      verify();
      const result = await task.invokeSemantic(hook, payload, signal, verify);
      verify();
      if (result.code !== 0 || task.fallback) throw invalid();
      const output = result.stdout.length ? JSON.parse(result.stdout.toString()) : {};
      const proposed = result.directive?.input ?? output.hookSpecificOutput?.updatedInput;
      if (proposed !== undefined) {
        if (event !== "tool.before" || !hook.replace_input || replacement) throw invalid();
        replacement = bashSnapshot(result.replacementJson ?? JSON.stringify(proposed), proposed);
        if (!isDeepStrictEqual({ ...replacement, command: call.input.command }, call.input)) throw invalid();
      }
    }
    return replacement;
  }

  async function before(input, id, { signal }) {
    if (!call || id !== call.id) return deny("Unverified Bash execution directory");
    try {
      if (call.phase !== "new") throw invalid();
      call.phase = "checking";
      const active = signalFor(signal);
      if (!call.produced) await once(call.producer, "end", {
        signal: AbortSignal.any([active, AbortSignal.timeout(5000)]),
      });
      call.input = bashSnapshot(call.raw, input.tool_input);
      const verify = () => {
        active.throwIfAborted();
        verifyDirectory();
        if (call.phase !== "checking" || input.session_id !== session || input.tool_use_id !== id ||
            input.cwd !== cwd || input.tool_name !== "Bash" || input.permission_mode !== "default" ||
            input.hook_event_name !== "PreToolUse" || !isDeepStrictEqual(input.tool_input, call.input)) throw invalid();
      };
      verify();
      call.replacement = await run("tool.before", call, active, verify);
      verify();
      call.phase = "checked";
      return call.replacement ? { hookSpecificOutput: {
        hookEventName: "PreToolUse", permissionDecision: "ask",
      } } : {};
    } catch {
      call.phase = "denied";
      return deny("AW could not approve this Bash call");
    }
  }

  async function permission(name, input, context) {
    if (!call || context.toolUseID !== call.id) return { behavior: "deny", message: "Unknown Bash call" };
    try {
      if (call.phase !== "checked") throw invalid();
      call.phase = "authorizing";
      const active = signalFor(context.signal);
      const verify = () => {
        active.throwIfAborted();
        verifyDirectory();
        if (call.phase !== "authorizing" || name !== "Bash" || context.toolUseID !== call.id ||
            !isDeepStrictEqual(call.input, input)) throw invalid();
      };
      verify();
      const choices = context.permissionOptions;
      if (choices !== undefined && (!Array.isArray(choices) ||
          !choices.some(choice => choice.outcome === "proceed_once" && choice.allowed === true))) throw invalid();
      const route = task.routes.hooks.find(h => h.event === "permission.request" && h.step === "$aw.permission");
      const selected = route && route.event_tools.some(t => ["*", "bash", "native:qoder-sdk:*", "native:qoder-sdk:Bash"].includes(t));
      if (selected) await run("permission.request", call, active, verify, permissions(context));
      // A forced callback exists solely to deliver the checked launcher. Preserve the
      // application's native decision on the logical command, including a native veto.
      if (nativeAuthorize) {
        const logical = structuredClone(input);
        const answer = await nativeAuthorize(name, logical, { ...context, signal: active });
        verify();
        if (answer?.behavior !== "allow" || !isDeepStrictEqual(logical, input) ||
            (answer.updatedInput !== undefined && !isDeepStrictEqual(answer.updatedInput, input))) throw invalid();
      } else if (!selected) throw invalid();
      await task.call({ method: "scope_policy", instance_id: task.binding.instance_id }, active);
      verify();
      call.phase = "consumed";
      return { behavior: "allow", permissionScope: "once", updatedInput: structuredClone(call.replacement ?? input) };
    } catch {
      call.phase = "denied";
      return { behavior: "deny", message: "AW could not authorize this Bash call" };
    }
  }
  return { record, before, permission };
}
