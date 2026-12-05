/** Native Cordis bindings shared by managed launches and cooperative Bridges. */
import { randomUUID } from "node:crypto";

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
        !["session.start", "input.submit", "tool.before", "permission.request", "tool.after", "security.violation", "turn.stop"].includes(hook.event) ||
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
  return selectors?.some(value =>
    ["*", name, "native:deepseek-harness:*", `native:deepseek-harness:${name}`].includes(value));
}

function selected(hook, name) {
  return (!hook.event_tools || matches(hook.event_tools, name)) &&
    (!hook.step_tools || matches(hook.step_tools, name));
}

function protects(hook, name, replacementStep) {
  return hook.event === "tool.after" && (hook.on_error === "withhold_result" || hook.step === replacementStep) &&
    selected(hook, name);
}

function unavailable(binding, name) {
  if (binding.unknown) return true;
  if (!binding.available || binding.available()) return false;
  return binding.hooks.some(hook => protects(hook, name, binding.replacement_step) ||
    (hook.event === "tool.before" && hook.step !== "$aw.observe" && selected(hook, name))) || binding.selected?.(name);
}

export async function evaluate(binding, event, payload, signal) {
  const hooks = binding.hooks.filter(hook => hook.event === event);
  const name = payload.tool_call?.name;
  // Once an event opens, the Service expects the complete ordered step list.
  if (name && (event === "tool.before" || event === "tool.after") &&
      !hooks.some(hook => selected(hook, name))) return {};
  let withhold = false;
  for (const hook of hooks) {
    try {
      const directive = await binding.invoke(hook, { ...payload, event }, signal);
      if (event === "tool.after" && directive.block) throw Error("invalid_native_directive");
      if (directive.aw_withheld) withhold = true;
      if (directive.block || directive.aw_replacement)
        return withhold ? { aw_withheld: true } : directive;
    } catch {
      process.stderr.write(`AW ${event}/${hook.step} failed; on_error=${hook.on_error}\n`);
      if (protects(hook, name, binding.replacement_step)) withhold = true;
      if (event !== "tool.after" && (hook.on_error === "block" || hook.ask && payload.raw_input_json !== undefined))
        return { block: true, reason: "AW hook failed; configured failure action blocked the event" };
    }
  }
  return withhold ? { aw_withheld: true } : {};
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
  const disposers = [];
  if (inputEnabled)
    disposers.push(
      ctx.on(
        "agent/pre-step",
        async ({ agent, messages, turn, signal }, next) => {
          if (binding(agent.id).unknown) return { kind: "reject" };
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
              binding(agent.id), "input.submit",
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
          return next();
        },
        { prepend: true },
      ),
    );
  disposers.push(
    ctx.on(
      "tools/pre-execute",
      async (exec, next) => {
        if (active.size >= 512 || active.has(exec.token))
          throw Error("AW execution capacity exceeded");
        const record = {
          binding: binding(exec.agent?.id),
          payload: {
            invocation_id: randomUUID(),
            session_id: identity(exec.agent?.id, "session id"),
            nested: exec.parent !== undefined,
            tool_call: {
              id: identity(exec.callId, "call id"),
              name: identity(exec.name, "tool name"),
              input: exec.arguments,
            },
          },
          denied: "AW preparation did not complete",
        };
        active.set(exec.token, record);
        if (unavailable(record.binding, exec.name)) {
          record.denied = "AW tool policy unavailable";
          return { kind: "deny", reason: record.denied };
        }
        await approvals?.prepare(exec, record);
        const directive = await evaluate(
          record.binding, "tool.before",
          { ...record.payload, event: "tool.before" },
          exec.signal,
        );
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
        if (!record) return "AW preparation was bypassed";
        if (record.denied) return record.denied;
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
        // Structured Bash and strict checks need the materialized result. Other
        // managed tools keep their existing pre-finalizer replacement boundary.
        if (resultGate && (exec.name === "bash" || record.binding.hooks.some(h =>
          h.on_error === "withhold_result" && selected(h, exec.name))))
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
        const directive = await evaluate(
          record.binding, "tool.after",
          { ...record.payload, event: "tool.after", tool_response: effective },
          exec.signal,
        );
        if (directive.aw_withheld) return { kind: "block", feedback: withheld().content };
        if (directive.aw_replacement && decision.kind === "accept")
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
    // Native denial and cancellation can reach publication before pre-execute ran.
    const skipped = (exec, result) => {
      try {
        const policy = active.get(exec.token)?.binding ?? binding(exec.agent?.id, { forPublication: true });
        return policy.hooks.some(hook => hook.on_error === "withhold_result" && selected(hook, exec.name))
          ? withheld() : result;
      } catch {
        // An unbound Bridge call has no admitted policy to authorize publication.
        return withheld();
      }
    };
    slot.current = {
      dispatch: approvals?.dispatch,
      async after(exec, result) {
        const record = active.get(exec.token);
        if (!record) return skipped(exec, result);
        if (record.checkedInPost) return result;
        const directive = await evaluate(record.binding, "tool.after",
          { ...record.payload, aw_result_gate: true, tool_response: result }, exec.signal);
        if (directive.aw_withheld) return withheld();
        return directive.aw_replacement ?? result;
      },
      skipped,
    };
    disposers.push(() => { slot.current = null; });
  }
  return () => {
    for (const dispose of disposers.reverse()) dispose();
    active.clear();
  };
}
