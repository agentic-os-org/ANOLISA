/** Native Cordis bindings shared by managed launches and cooperative Bridges. */
import { callbackFailure, enforcesTool, eventHooks, matchesTool, opensToolEvent, protectsResult, requiresBefore, resultInputJson, selectsTool } from "./tool-hooks.mjs";
import { randomUUID } from "node:crypto";
import { isDeepStrictEqual } from "node:util";

const freeze = (value) => {
  for (const child of Object.values(value)) if (typeof child === "object") freeze(child);
  return Object.freeze(value);
};
// DeepSeek's canonical cancellation results, without additional contexts.
const CANCELLATIONS = freeze(Object.fromEntries([
  ["ABORTED", "tool call aborted"],
  ["ABORTED_BEFORE_DISPATCH", "tool call aborted before dispatch"],
].map(([code, message]) => [code, {
  content: [{ type: "text", text: `Error: ${message}` }],
  isError: true,
  error: { message, info: { name: "AbortError", code } },
}])));

/** Only an exact native cancellation (of one category, if given) may skip AW checks. */
export function isCanonicalCancellation(result, code = result?.error?.info?.code) {
  return Object.hasOwn(CANCELLATIONS, code) && isDeepStrictEqual(result, CANCELLATIONS[code]);
}

export function identity(value, label) {
  if (
    typeof value !== "string" ||
    !value.trim() ||
    Buffer.byteLength(value) > 512
  )
    throw Error(`DeepSeek requires bounded ${label}`);
  return value;
}

export function validatePolicy(config) {
  if (
    !Array.isArray(config.hooks) ||
    config.hooks.some(
      (hook) =>
        !["compact.before", "session.start", "input.submit", "tool.before", "permission.request", "tool.after", "security.violation", "turn.stop"].includes(hook.event) ||
        !hook.step ||
        (hook.replace_result !== undefined && hook.replace_result !==
          (hook.event === "tool.after" && hook.step === config.replacement_step)) ||
        [hook.event_tools, hook.step_tools].some(selectors => selectors !== undefined &&
          (!Array.isArray(selectors) || !selectors.length || selectors.some(s => typeof s !== "string"))) ||
        !(["block", "report"].includes(hook.on_error) ||
          (hook.event === "tool.after" && hook.on_error === "withhold_result")) ||
        !Number.isInteger(hook.budget_ms) ||
        hook.budget_ms < 1 ||
        hook.budget_ms > 55000,
    )
  )
    throw Error("Invalid AW DeepSeek routes");
  const after = config.hooks.filter((hook) => hook.event === "tool.after");
  if (
    config.replacement_step != null &&
    after.at(-1)?.step !== config.replacement_step
  )
    throw Error("AW replacement must be the final after step");
}

export function matches(selectors, name) {
  return matchesTool(selectors, name, "deepseek-harness");
}

export function selected(hook, name) {
  return selectsTool(hook, name, "deepseek-harness");
}

function protects(binding, name) {
  return binding.hooks.some(hook => protectsResult(hook, name, "deepseek-harness", binding.replacement_step));
}

function strict(binding, name) {
  return binding.hooks.some(hook => hook.on_error === "withhold_result" &&
    protectsResult(hook, name, "deepseek-harness", binding.replacement_step));
}

function unavailable(binding, name) {
  if (binding.unknown) return true;
  if (!binding.available || binding.available()) return false;
  return binding.hooks.some(hook => !hook.assurance && protectsResult(hook, name, "deepseek-harness", binding.replacement_step)) || binding.hooks.some(hook =>
    requiresBefore(hook, name, "deepseek-harness")) || binding.selected?.(name);
}

function checkCancellation(binding, signal) {
  signal?.throwIfAborted();
  binding.signal?.throwIfAborted();
}

export async function evaluate(binding, event, payload, signal) {
  checkCancellation(binding, signal);
  const name = payload.tool_call?.name;
  const hooks = eventHooks(binding.hooks, event, name, "deepseek-harness");
  let withhold = false;
  for (const hook of hooks) {
    try {
      let native = { ...payload, event };
      if (event === "tool.after" && hook.optional_tool_input) {
        const encoded = JSON.stringify(payload.tool_call.input);
        const bounded = resultInputJson(encoded, hooks);
        if (bounded !== encoded)
          native.tool_call = { ...payload.tool_call, input: JSON.parse(bounded) };
      }
      const directive = await binding.invoke(hook, native, signal);
      checkCancellation(binding, signal);
      if (event === "tool.after" && directive.block) throw Error("invalid_native_directive");
      if (directive.aw_withheld) withhold = true;
      if (directive.block || directive.aw_replacement)
        return withhold ? { aw_withheld: true } : directive;
    } catch (error) {
      checkCancellation(binding, signal);
      process.stderr.write(`AW ${event}/${hook.step} failed; cause=${callbackFailure(error)}; on_error=${hook.on_error}\n`);
      if (protectsResult(hook, name, "deepseek-harness", binding.replacement_step) ||
          (hook.step === binding.replacement_step && protects(binding, name)))
        withhold = true;
      if (event !== "tool.after" && (event !== "tool.before" || !name || enforcesTool(hook, name, "deepseek-harness")) &&
          (hook.on_error === "block" || hook.ask && payload.raw_input_json !== undefined))
        return { block: true, reason: "AW hook failed; configured failure action blocked the event" };
    }
  }
  return withhold ? { aw_withheld: true } : {};
}

// The registry must publish exactly once to retire the execution. On cancellation
// leave the native outcome intact until its publication gate selects a safe result.
async function evaluateAfter(binding, payload, signal) {
  try {
    return await evaluate(binding, "tool.after", payload, signal);
  } catch (error) {
    if (signal?.aborted || binding.signal?.aborted) return undefined;
    throw error;
  }
}

// DSH opens manual transactions while idle and automatic ones inside a turn.
export function compactObservation(sessionId, { compactionId, turn }) {
  return {
    seam: "compaction/start", session_id: sessionId,
    compaction: { id: compactionId, trigger: turn === null ? "manual" : "automatic" },
    ...(turn == null ? {} : { turn_id: String(turn) }),
  };
}

export function observeSessionStart(binding, sessionId, fields, signal) {
  return evaluate(binding, "session.start", {
    session_id: identity(sessionId, "session id"), ...fields,
  }, signal);
}

function withheld() {
  const message = "AW withheld the tool result";
  return { isError: true, content: [{ type: "text", text: message }], error: { message } };
}

export function installTools(ctx, binding, { inputEnabled, resultGate, completed, approvals, cooperative = false }) {
  const slot = ctx.tools?.[Symbol.for("aw.deepseek.resultGate")];
  if (resultGate && slot?.current !== null)
    throw Error("AW requires one preloaded DeepSeek result gate per ToolRuntime");
  if (approvals && !slot?.approvalDispatch)
    throw Error("AW requires the verified DeepSeek Bash dispatch gate");
  const active = new Map();
  // Keep the original policy across disposal without retaining the invocation payload.
  const admitted = new WeakMap();
  const disposers = [];
  if (inputEnabled)
    disposers.push(
      ctx.on(
        "agent/pre-step",
        async ({ agent, messages, turn, signal }, next) => {
          const policy = binding(agent.id);
          checkCancellation(policy, signal);
          if (policy.unknown) return { kind: "reject" };
          for (const message of messages) {
            if (
              !Array.isArray(message.content) ||
              message.content.some(
                (part) => part?.type !== "text" || typeof part.text !== "string",
              )
            ) {
              process.stderr.write("AW input.submit: unsupported content\n");
              return { kind: "reject" };
            }
            const directive = await evaluate(
              policy, "input.submit",
              {
                event: "input.submit",
                session_id: identity(agent.id, "session id"),
                aw_turn_id: identity(
                  `${turn}:${identity(message.id, "message id")}`,
                  "turn id",
                ),
                input_text: message.content.map((part) => part.text).join("\n"),
              },
              signal,
            );
            if (directive.block) {
              process.stderr.write(
                `AW input.submit: ${directive.reason ?? "Blocked by AW policy"}\n`,
              );
              return { kind: "reject" };
            }
          }
          checkCancellation(policy, signal);
          return next();
        },
        { prepend: true },
      ),
    );
  disposers.push(
    ctx.on(
      "tools/pre-execute",
      async (exec, next) => {
        const policy = binding(exec.agent?.id);
        checkCancellation(policy, exec.signal);
        if (active.size >= 512 || active.has(exec.token)) {
          if (!active.has(exec.token) && policy.explicit_hooks &&
              !policy.unknown && !policy.selected?.(exec.name) && !policy.hooks.some(hook =>
                requiresBefore(hook, exec.name, "deepseek-harness"))) {
            admitted.set(exec, {binding: policy, name: exec.name});
            return next();
          }
          if (cooperative) return { kind: "deny", reason: "AW execution capacity exceeded" };
          throw Error("AW execution capacity exceeded");
        }
        const record = { binding: policy, name: exec.name, denied: "AW preparation did not complete" };
        active.set(exec.token, record);
        if (resultGate) admitted.set(exec, { binding: policy, name: exec.name });
        if (unavailable(policy, exec.name)) {
          record.denied = "AW tool policy unavailable";
          return { kind: "deny", reason: record.denied };
        }
        // Keep the guard tied to the original tool without reading unrelated arguments.
        if (cooperative && !policy.selected?.(exec.name) && !opensToolEvent(
          policy.hooks.filter(h => h.event === "tool.before" || h.event === "tool.after"),
          exec.name, "deepseek-harness",
        )) {
          record.denied = undefined;
          return next();
        }
        try {
          record.payload = {
            invocation_id: randomUUID(),
            session_id: identity(exec.agent?.id, "session id"),
            nested: exec.parent !== undefined,
            tool_call: {
              id: identity(exec.callId, "call id"),
              name: identity(exec.name, "tool name"),
              input: exec.arguments,
            },
          };
          await approvals?.prepare(exec, record);
        } catch (error) {
          checkCancellation(policy, exec.signal);
          if (!cooperative) throw error;
          return { kind: "deny", reason: record.denied };
        }
        const directive = await evaluate(
          record.binding, "tool.before",
          { ...record.payload, event: "tool.before" },
          exec.signal,
        );
        checkCancellation(policy, exec.signal);
        if (directive.block) {
          record.denied = directive.reason ?? "Blocked by AW policy";
          return { kind: "deny", reason: record.denied };
        }
        if (!approvals) {
          record.denied = undefined;
          return next();
        }
        const decision = await approvals.decision(exec, await next());
        record.denied = undefined;
        return decision;
      },
      { prepend: true },
    ),
  );
  // Guards are synchronous and monotonic. They consume the async decision and
  // also deny an outer plugin's allow that bypassed AW's pre-execute listener.
  disposers.push(
    ctx.tools.guard(
      (exec) => {
        const record = active.get(exec.token);
        if (!record) return admitted.get(exec)?.name === exec.name ? undefined : "AW preparation was bypassed";
        checkCancellation(record.binding, exec.signal);
        if (record.denied) return record.denied;
        if (record.name !== exec.name) return "AW tool identity changed";
        if (unavailable(record.binding, exec.name)) return "AW tool policy unavailable";
        return approvals?.guard(exec);
      },
    ),
  );
  if (!cooperative) disposers.push(
    ctx.on(
      "tools/post-execute",
      async (exec, result, next) => {
        const decision = await next();
        const record = active.get(exec.token);
        if (!record) return decision;
        // Value and block decisions acquire their final text or error fields in
        // native post-execute. Ordinary compression still precedes finalization.
        if (resultGate && (exec.name === "bash" || strict(record.binding, exec.name) ||
            (protects(record.binding, exec.name) &&
              (Object.hasOwn(decision, "value") || decision.kind === "block"))))
          return decision;
        record.checkedInPost = true;
        // A value replacement requires native schema/render processing before its
        // text is known. Never compress that unmaterialized value or nested PTC data.
        if (Object.hasOwn(decision, "value")) return decision;
        const effective =
          decision.kind === "block"
            ? { content: decision.feedback, isError: true }
            : {
                ...result,
                ...(decision.content === undefined
                  ? {}
                  : { content: decision.content }),
              };
        const directive = await evaluateAfter(
          record.binding,
          { ...record.payload, event: "tool.after", tool_response: effective },
          exec.signal,
        );
        if (directive?.aw_withheld || (!directive && protects(record.binding, exec.name))) {
          // Keep a cancelled outcome until the gate can distinguish a native
          // error from a successful result superseded by cancellation.
          record.withheld = true;
          if (!directive && resultGate) return decision;
          return { kind: "block", feedback: withheld().content };
        }
        if (directive?.aw_replacement && decision.kind === "accept")
          return { ...decision, content: directive.aw_replacement.content };
        return decision;
      },
      { prepend: true },
    ),
  );
  disposers.push(ctx.on("tools/result", (exec, result) => {
    const record = active.get(exec.token);
    active.delete(exec.token);
    if (record) completed?.set(result, record);
  }));
  if (resultGate) {
    // Strict policies also cover native denials and cancellations. A reporting
    // replacement can preserve a verified refusal or a fresh cancellation.
    const failed = (policy, name, fallback) =>
      strict(policy, name) ? withheld() : fallback?.() ?? withheld();
    const skipped = (exec, result, fallback) => {
      try {
        const record = admitted.get(exec);
        if (record && record.name !== exec.name) return withheld();
        const policy = record?.binding ?? binding(exec.agent?.id, { forPublication: true });
        if (policy.unknown) return fallback?.() ?? withheld();
        return protects(policy, exec.name) ? failed(policy, exec.name, fallback) : result;
      } catch {
        // An unbound Bridge call has no admitted policy to authorize publication.
        return withheld();
      }
    };
    slot.current = {
      dispatch(exec, tool) {
        // Around listeners can suspend after the monotonic guard returns.
        admitted.get(exec)?.binding.signal?.throwIfAborted();
        approvals?.dispatch(exec, tool);
      },
      async after(exec, result, fallback) {
        const record = active.get(exec.token);
        if (!record) return skipped(exec, result, fallback);
        if (record.name !== exec.name) return withheld();
        if (record.withheld) return failed(record.binding, exec.name, fallback);
        if (!record.payload) return skipped(exec, result, fallback);
        if (record.checkedInPost) return result;
        const directive = await evaluateAfter(record.binding,
          { ...record.payload, aw_result_gate: true, tool_response: result }, exec.signal);
        if (!directive) return skipped(exec, result, fallback);
        if (directive.aw_withheld) return failed(record.binding, exec.name, fallback);
        return directive.aw_replacement ?? result;
      },
      skipped,
      cancelled: isCanonicalCancellation,
    };
    disposers.push(() => { slot.current = null; });
  }
  return () => {
    for (const dispose of disposers.reverse()) dispose();
    active.clear();
  };
}
