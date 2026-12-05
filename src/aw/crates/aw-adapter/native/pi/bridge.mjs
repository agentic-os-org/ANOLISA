/** Compose AW with Pi's installed callbacks, preserving native permission and result semantics. */
import { run } from "./transport.mjs";
import { modelProducer } from "./producer.mjs";
import { randomUUID } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import { realpathSync, readFileSync, writeFileSync, renameSync, unlinkSync } from "node:fs";

export function configuration(config = JSON.parse(readFileSync(process.env.AW_NATIVE_CONFIG, "utf8"))) {
  for (const key of ["executable", "binding", "ready_path", "ready_token"]) {
    if (typeof config[key] !== "string" || !config[key])
      throw new Error(`Missing AW ${key}`);
  }
  return validateRoutes(config);
}

export function validateRoutes(config) {
  if (!Array.isArray(config.hooks))
    throw new Error("AW hooks must be an array");
  for (const hook of config.hooks) {
    if (
      !["compact.before", "session.start", "input.submit", "tool.before", "tool.after", "turn.stop", "session.end"].includes(hook.event) ||
      typeof hook.step !== "string" ||
      !hook.step ||
      !["report", "block", "withhold_result"].includes(hook.on_error) ||
      (hook.on_error === "withhold_result" && hook.event !== "tool.after") ||
      [hook.event_tools, hook.step_tools].some(selectors => selectors !== undefined &&
        (!Array.isArray(selectors) || !selectors.length || selectors.some(s => typeof s !== "string"))) ||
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

// Pi retains the native name as the normalized tool name.
function matchesTool(selectors, name) {
  return selectors === undefined || selectors.some(selector => selector.startsWith("native:")
    ? selector === `native:pi:${name}` || selector === "native:pi:*"
    : selector === "*" || selector === name);
}

function identifier(value, label) {
  if (
    typeof value !== "string" ||
    !value.trim() ||
    Buffer.byteLength(value) > 512
  ) {
    throw new Error(`Pi requires nonempty ${label} up to 512 bytes`);
  }
  return value;
}

async function invoke(config, hook, payload, signal, verify) {
  const input = Buffer.from(JSON.stringify(payload));
  if (input.length > 1024 * 1024) throw new Error("native_input_limit");
  if (signal?.aborted) throw new Error("callback_aborted");
  // A scoped invoke can await before encoding. Bind replacement validation and
  // adoption to the same wire snapshot even if the tool retains its result.
  if (hook.event === "tool.after" && hook.step === config.replacement_step)
    payload = { ...JSON.parse(input), tool_call: payload.tool_call };
  const response = config.scope
    ? (hook.event === "session.end"
        ? await config.scope.command("invoke", {
            scope: config.scope.handle, native_input: input.toString("utf8"),
          }, hook.budget_ms + 3000, hook)
        : await config.scope.invoke(hook, payload, signal, verify))
    : await run(config.executable, ["hook", "--adapter", "pi", "--binding", config.binding,
        "--event", hook.event, "--step", hook.step, "--on-error", hook.on_error],
        input, hook.budget_ms + 3000, signal);
  const { code, stdout } = response;
  if (verify && code === 2 && response.reasonCode)
    return { block: true, reason: response.reasonCode };
  if (code !== 0) throw new Error(`callback_exit_${code}`);
  let directive;
  try { directive = stdout.length ? JSON.parse(stdout.toString("utf8")) : {}; }
  catch { throw new Error("invalid_pi_directive_json"); }
  if (
    !directive ||
    typeof directive !== "object" ||
    Array.isArray(directive) ||
    Object.keys(directive).some(
      (key) => !["block", "reason", "aw_replacement", "aw_withheld", "aw_updated_input"].includes(key),
    ) ||
    (directive.block !== undefined &&
      typeof directive.block !== "boolean") ||
    (directive.reason !== undefined &&
      typeof directive.reason !== "string") ||
    (hook.event === "tool.after" && directive.block === true)
  ) {
    throw new Error("unsupported_pi_directive");
  }
  if (Object.hasOwn(directive, "aw_updated_input") &&
      (hook.event !== "tool.before" ||
       Object.keys(directive).length !== 1 || !directive.aw_updated_input || typeof directive.aw_updated_input !== "object" ||
       Array.isArray(directive.aw_updated_input))) throw new Error("invalid_pi_input_replacement");
  if (verify && directive.aw_updated_input) {
    // Bind the ledger to Provider number tokens as well as Pi's executable projection.
    directive.wireInput = config.scope.approvalInput(response.replacementJson, directive.aw_updated_input);
  }
  if (Object.hasOwn(directive, "aw_withheld") &&
      (hook.event !== "tool.after" || hook.on_error !== "withhold_result" ||
       directive.aw_withheld !== true || Object.keys(directive).length !== 1))
    throw new Error("unauthorized_pi_withholding");
  if (Object.hasOwn(directive, "aw_replacement")) {
    if (
      hook.event !== "tool.after" ||
      hook.step !== config.replacement_step
    ) {
      throw new Error("unauthorized_pi_replacement");
    }
    directive.paired = validateReplacement(payload.tool_response, directive.aw_replacement);
  }
  return directive;
}

// Only projected text fields may change in the returned envelope.
function validateReplacement(result, replacement) {
  if (
    !result ||
    !replacement ||
    typeof replacement !== "object" ||
    Array.isArray(replacement) ||
    !Array.isArray(result.content) ||
    result.content.length !== 1 ||
    result.content[0]?.type !== "text" ||
    !Array.isArray(replacement.content) ||
    replacement.content.length !== 1 ||
    replacement.content[0]?.type !== "text"
  ) {
    throw new Error("invalid_pi_replacement");
  }
  const text = replacement.content[0].text;
  if (
    typeof text !== "string" ||
    !text ||
    Buffer.byteLength(text) > 1024 * 1024
  ) {
    throw new Error("invalid_pi_replacement_text");
  }
  const paired = result.isError === false && typeof result.content[0].text === "string" &&
    Object.hasOwn(result.structuredContent ?? {}, "output") &&
    result.structuredContent.output === result.content[0].text;
  const expected = { ...result, content: [{ ...result.content[0], text }] };
  if (paired) expected.structuredContent = { ...result.structuredContent, output: text };
  if (!isDeepStrictEqual(expected, replacement))
    throw new Error("pi_replacement_changed_native_metadata");
  return paired;
}

function isBoundBuiltin(session, context, name) {
  // Pi loadouts can copy a tool to change its description while retaining its execute function.
  const base = session._baseToolDefinitions?.get(name);
  const execute = context.context?.tools?.find(tool => tool.name === name)?.execute;
  return Object.hasOwn(session, "_baseToolsOverride") && !session._baseToolsOverride &&
    base !== undefined && session.getToolDefinition?.(name) === base &&
    typeof execute === "function" && session._toolRegistry?.get(name)?.execute === execute;
}

/** Install after createAgentSession returns; resolve durable session identity at each preparation. */
export function installSessionBridge(session, cwd, scope = null, policy = configuration()) {
  // Built-in tools retain the extension context's cwd string. A symlink alias can be retargeted.
  const toolCwd = session.extensionRunner?.createContext?.().cwd;
  if (typeof toolCwd !== "string" || toolCwd !== cwd)
    throw new Error("Pi tool directory must match the admitted cwd");
  const config = { ...(scope ? validateRoutes(policy) : configuration(policy)), scope };
  const agent = session.agent;
  if (!agent || typeof session.sessionManager?.getSessionId !== "function") {
    throw new Error("AW requires a Pi Coding AgentSession");
  }
  if (agent[installed])
    throw new Error("AW Pi bridge already installed on this Agent");
  const runner = session.extensionRunner;
  if (config.hooks.some(hook => hook.event === "compact.before") &&
      (typeof runner.hasHandlers !== "function" || typeof runner.emit !== "function"))
    throw new Error("AW compact.before requires Pi extension dispatch");
  const previousBefore = agent.beforeToolCall;
  const previousAfter = agent.afterToolCall;
  const active = new Map();
  const checkedResults = new Map();
  const beforeRoutes = config.hooks.filter(
    (hook) => hook.event === "tool.before",
  );
  const askRoutes = beforeRoutes.filter(hook => hook.ask);
  const producer = scope ? modelProducer(scope, askRoutes.length > 0) : null;
  const inputRoute = beforeRoutes.find(hook => hook.replace_input);
  const afterRoutes = config.hooks.filter(
    (hook) => hook.event === "tool.after",
  );
  const strict = afterRoutes.some(hook => hook.on_error === "withhold_result");
  const previousEvents = agent.processEvents;
  if (strict && typeof previousEvents !== "function")
    throw new Error("AW strict Pi output requires the native event dispatch seam");
  const evaluate = async (routes, payload, signal, rewrite = false, verify) => {
    let withhold = false;
    for (const hook of routes) {
      try {
        const directive = await invoke(config, hook, payload, signal, verify);
        verify?.();
        if (directive.aw_updated_input) {
          // Service publishes checked arguments on the final callback, including early rewrites.
          if (!rewrite || hook !== routes.at(-1)) throw new Error("invalid_pi_input_replacement");
          return { input: directive.aw_updated_input, wireInput: directive.wireInput };
        }
        if (directive.aw_withheld) { withhold = true; continue; }
        if (Object.hasOwn(directive, "aw_replacement"))
          return withhold ? { withhold: true } : { replacement: directive.aw_replacement, paired: directive.paired };
        if (directive.block)
          return {
            block: true,
            reason: directive.reason ?? "Blocked by AW policy",
          };
      } catch (error) {
        process.stderr.write(
          `AW ${hook.event} step ${hook.step} failed: ${error.message}; on_error=${hook.on_error}\n`,
        );
        // A report-configured fault keeps the unchecked native result and
        // lets the session continue: identity, cleanup and cancellation
        // failures latch scope.failed on their own before reaching here.
        if (
          config.scope &&
          error.message !== "callback_aborted" &&
          !config.scope.failed &&
          hook.event === "tool.after" &&
          hook.on_error === "report"
        ) {
          continue;
        }
        if (config.scope) {
          config.scope.failed = true;
          agent.abort();
          throw new Error("AW managed task stopped after a callback failure");
        }
        if (hook.event === "tool.after" && hook.on_error === "withhold_result")
          throw new Error("AW post-tool check failed; result withheld by policy");
        if (hook.event === "tool.before" && hook.on_error === "block") {
          return {
            block: true,
            reason:
              "AW hook failed; configured failure action blocked the tool",
          };
        }
      }
    }
    return withhold ? { withhold: true } : undefined;
  };
  const nativeBefore = async (context, signal, checked) => {
    if (!previousBefore) return;
    if (!checked) return previousBefore.call(agent, context, signal);
    // Pi retains validated args for execution, including while it prepares parallel calls.
    const view = { ...context, args: structuredClone(context.args) };
    const result = await previousBefore.call(agent, view, signal);
    if (result?.block || isDeepStrictEqual(view.args, context.args)) return result;
    return { block: true, reason: "Native callback changed checked arguments" };
  };
  let before = async function (context, signal) {
    config.scope?.checkExecution();
    const raw = producer?.claim(context);
    const toolName = identifier(context.toolCall.name, "tool name");
    const rewrite = inputRoute && matchesTool(inputRoute.event_tools, toolName) &&
      matchesTool(inputRoute.step_tools, toolName);
    const postPermission = rewrite && inputRoute.post_permission === true;
    const approval = askRoutes.some(hook => matchesTool(hook.event_tools, toolName) &&
      matchesTool(hook.step_tools, toolName));
    const unsupportedHandoff = postPermission && !isBoundBuiltin(session, context, toolName);
    const earlyRewrite = rewrite && !postPermission;
    const call = identifier(context.toolCall.id, "tool call id");
    const sessionId = identifier(session.sessionManager.getSessionId(), "session id");
    const args = approval ? structuredClone(context.args) : undefined;
    const approvedExecute = approval && session._toolRegistry?.get(toolName)?.execute;
    const checkApproval = () => {
      signal?.throwIfAborted();
      config.scope.checkExecution();
      if (toolName !== "bash" || !isBoundBuiltin(session, context, toolName) ||
          approvedExecute !== session._toolRegistry.get(toolName)?.execute ||
          context.toolCall.id !== call || context.toolCall.name !== toolName ||
          (context.assistantMessage && !context.assistantMessage.content.includes(context.toolCall)) ||
          session.sessionManager.getSessionId() !== sessionId ||
          session.extensionRunner.createContext().cwd !== cwd || realpathSync(cwd) !== cwd ||
          !isDeepStrictEqual(args, context.args) || !isDeepStrictEqual(args, context.toolCall.arguments))
        throw new Error("Pi approval snapshot changed or the tool is not the built-in Bash");
    };
    let wireInput;
    if (approval) {
      checkApproval();
      wireInput = scope.approvalInput(raw, args);
    }
    let original = earlyRewrite ? undefined : await nativeBefore(context, signal, postPermission || approval);
    if (original?.block) return original;
    if (unsupportedHandoff)
      return { block: true, reason: "AW execution handoff requires a bound Pi built-in tool" };
    const identity = {
      invocation_id: scope ? call : randomUUID(),
      session_id: sessionId,
      tool_call: {
        id: call,
        name: toolName,
        input: wireInput ?? JSON.parse(JSON.stringify(context.args)),
      },
    };
    if (active.has(call))
      throw new Error("Duplicate in-flight Pi tool call id");
    if (active.size >= (config.scope?.invocationLimit ?? 512))
      throw new Error("AW Pi in-flight tool capacity exceeded");
    if (config.scope)
      await config.scope.register(identity.invocation_id, identity.tool_call.name, identity.tool_call.input);
    const denied = await evaluate(
      beforeRoutes,
      { ...identity, event: "tool.before", ...(approval && { raw_input_json: raw, cwd }) },
      signal,
      rewrite,
      approval ? checkApproval : undefined,
    );
    if (denied?.block) {
      if (config.scope) await config.scope.finish(identity.invocation_id);
      return denied;
    }
    if (approval) {
      await config.scope.validate();
      checkApproval();
    }
    if (denied?.input) {
      for (const key of Object.keys(context.args)) delete context.args[key];
      Object.defineProperties(context.args, Object.getOwnPropertyDescriptors(structuredClone(denied.input)));
      identity.tool_call.input = denied.wireInput ?? denied.input;
    }
    if (earlyRewrite) {
      original = await nativeBefore(context, signal, true);
      if (original?.block) {
        if (config.scope) await config.scope.finish(identity.invocation_id);
        return original;
      }
    }
    if (config.scope && !approval) await config.scope.validate();
    active.set(call, { identity, object: context.toolCall });
    return original;
  };
  let after = async function (context, signal) {
    config.scope?.checkExecution();
    const entry = active.get(context.toolCall.id);
    const identity = entry?.identity;
    if (config.scope && entry?.object !== context.toolCall)
      throw new Error("AW rejected a stale Pi completion object");
    if (!identity && config.scope) {
      config.scope.failed = true;
      agent.abort();
      throw new Error("AW managed completion lacks preparation identity");
    }
    if (!identity) {
      process.stderr.write(
        "AW tool.after skipped: completed call lacks preparation identity\n",
      );
      if (strict) throw new WithheldResult();
      return await previousAfter?.call(agent, context, signal);
    }
    let original;
    try { original = await previousAfter?.call(agent, context, signal); }
    catch (error) {
      if (strict) throw new Error("AW native after callback failed; result withheld by policy");
      throw error;
    }
    const result = { ...context.result };
    for (const key of ["content", "details", "usage", "terminate"]) {
      result[key] = original?.[key] ?? result[key];
    }
    // Pi drops stale structured output when a native callback replaces content.
    const structuredContent = original?.structuredContent ??
      (original?.content ? undefined : result.structuredContent);
    if (structuredContent === undefined) delete result.structuredContent;
    else result.structuredContent = structuredContent;
    const isError = original?.isError ?? context.isError;
    const response = { ...result, isError };
    let checked;
    try {
      if (strict) {
        // Reject uncloneable native results and deliver only the JSON fields
        // visible to the Provider, including when the check returns no override.
        try { checked = JSON.parse(JSON.stringify(structuredClone(response))); }
        catch { throw new Error("AW could not snapshot tool result; result withheld by policy"); }
      }
      const directive = await evaluate(
        afterRoutes,
        { ...identity, event: "tool.after", tool_response: checked ?? response },
        signal,
      );
      // Pi's native error path discards the entire unchecked result envelope.
      if (directive?.withhold) throw new WithheldResult();
      if (directive?.replacement) {
        checked = directive.replacement;
        if (!directive.paired) delete checked.structuredContent;
      }
    } finally {
      if (config.scope) await config.scope.finish(identity.invocation_id);
      active.delete(context.toolCall.id);
    }
    if (checked) {
      if (events) {
        const finalResult = { ...checked };
        // The callback carries isError separately from the native result.
        if (!Object.hasOwn(result, "isError")) delete finalResult.isError;
        checkedResults.set(context.toolCall.id, finalResult);
      }
      // A truthy override makes Pi allocate a fresh final result envelope.
      return checked;
    }
    return original;
  };
  if (config.scope) {
    const guarded = (callback) => async (context, signal) => {
      try { return await callback(context, signal); }
      catch (error) {
        if (!(error instanceof WithheldResult)) { config.scope.failed = true; agent.abort(); }
        throw error;
      }
    };
    before = guarded(before);
    after = guarded(after);
  }
  let managed = true;
  const gateResults = strict || (config.replacement_step != null && typeof previousEvents === "function");
  const events = gateResults ? async function (event) {
    if (managed && strict && event.type === "tool_execution_update") return;
    if (managed && event.type === "tool_execution_end") {
      const result = checkedResults.get(event.toolCallId);
      checkedResults.delete(event.toolCallId);
      if (result) {
        // Pi merges overrides using ?? and keeps extra fields from execute().
        // Replace those aliases on its fresh envelope before any subscriber or
        // model message can observe it, including null/absent and extra fields.
        for (const key of Reflect.ownKeys(event.result)) delete event.result[key];
        Object.defineProperties(event.result, Object.getOwnPropertyDescriptors(result));
      }
    }
    return await previousEvents.call(this, event);
  } : null;
  // ponytail: descriptors last for this Agent; rebind with a fresh factory result.
  for (const [key, callback] of [
    ["beforeToolCall", before],
    ["afterToolCall", after],
    ...(events ? [["processEvents", events]] : []),
  ]) {
    let current = callback;
    Object.defineProperty(agent, key, {
      configurable: false,
      enumerable: true,
      get: () => current,
      set(value) {
        if (managed)
          throw new Error(
            `AW owns ${key}; configure callbacks in createSession`,
          );
        current = value;
      },
    });
  }
  agent[installed] = true;
  const lifecycle = {
    "compact.before": config.hooks.filter(hook => hook.event === "compact.before"),
    "session.start": config.hooks.filter(hook => hook.event === "session.start"),
    "turn.stop": config.hooks.filter(hook => hook.event === "turn.stop"),
    "session.end": config.hooks.filter(hook => hook.event === "session.end"),
  };
  const reportsLifecycle = Object.values(lifecycle).some(hooks => hooks.length);
  const lifecycleSession = reportsLifecycle
    ? identifier(session.sessionManager.getSessionId(), "session id")
    : undefined;
  const sessionEpoch = reportsLifecycle ? randomUUID() : undefined;
  const pendingLifecycle = new Set();
  let nativeTurn;
  async function observeLifecycle(event, fields) {
    const payload = { event, session_id: lifecycleSession, session_epoch: sessionEpoch, ...fields };
    for (const hook of lifecycle[event]) {
      try {
        const directive = await invoke(config, hook, payload);
        if (Object.keys(directive).length)
          throw new Error("Lifecycle observation returned a directive");
      } catch (error) {
        process.stderr.write(`AW ${event}/${hook.step} failed: ${error.message}\n`);
      }
    }
  }
  let restoreCompact;
  if (lifecycle["compact.before"].length) {
    // Pi skips dispatch when no extension subscribes. Preserve the native
    // handlers' cancellation and custom summary by returning their exact result.
    const { hasHandlers, emit } = runner;
    const handles = type => type === "session_before_compact" || hasHandlers.call(runner, type);
    const dispatch = async (event, ...args) => {
      if (event.type === "session_before_compact") {
        const trigger = event.reason === "manual" ? "manual"
          : ["threshold", "overflow"].includes(event.reason) ? "automatic" : "unknown";
        await observeLifecycle("compact.before", {
          session_id: session.sessionManager.getSessionId(),
          compaction: { id: randomUUID(), trigger },
        });
      }
      return emit.call(runner, event, ...args);
    };
    runner.hasHandlers = handles;
    runner.emit = dispatch;
    restoreCompact = () => {
      if (runner.hasHandlers === handles) runner.hasHandlers = hasHandlers;
      if (runner.emit === dispatch) runner.emit = emit;
    };
  }
  // Immediate abort and native errors may skip afterToolCall; the completion event still closes state.
  const unsubscribe = agent.subscribe((event) => {
    if (event.type === "tool_execution_end") {
      active.delete(event.toolCallId);
      producer?.retire(event.toolCallId);
    }
    if (lifecycle["turn.stop"].length && event.type === "turn_start") nativeTurn = randomUUID();
    if (event.type === "turn_end" && nativeTurn) {
      const turnId = nativeTurn;
      nativeTurn = undefined;
      const reason = event.message?.stopReason;
      if (typeof reason !== "string" || !reason.trim()) return;
      const report = observeLifecycle("turn.stop", { turn_id: turnId, reason })
        .finally(() => pendingLifecycle.delete(report));
      pendingLifecycle.add(report);
      return report;
    }
  });
  return {
    async sessionStart() {
      await observeLifecycle("session.start", {});
    },
    async sessionEnd(reason) {
      await Promise.allSettled(pendingLifecycle);
      await observeLifecycle("session.end", { reason });
    },
    async submit(text, turn, signal, skill) {
      const hooks = config.hooks.filter(hook => hook.event === "input.submit");
      if (!hooks.length) return;
      const payload = { ...skill, event: "input.submit", text, aw_turn_id: turn,
        session_id: identifier(session.sessionManager.getSessionId(), "session id") };
      // Reject local encoding errors before consuming the service sequence.
      if (Buffer.byteLength(JSON.stringify(payload)) > 1024 * 1024)
        throw new Error("native_input_limit");
      if (config.scope) payload.aw_turn_id = await scope.nextSubmission();
      try {
        for (const hook of hooks) {
          let directive;
          try { directive = await invoke(config, hook, payload, signal); }
          catch (error) {
            scope.checkExecution();
            if (signal.aborted) throw new Error("AW input check cancelled");
            process.stderr.write(`AW input.submit/${hook.step} failed: ${error.message}; on_error=${hook.on_error}\n`);
            if (hook.on_error === "block") throw new Error("AW input check failed; submission blocked");
            continue;
          }
          scope.checkExecution();
          if (signal.aborted) throw new Error("AW input check cancelled");
          if (directive.block) throw new Error(directive.reason ?? "Input blocked by AW policy");
        }
      } finally {
        if (config.scope) {
          // Cleanup retains its own bounded transport after cancellation fences execution.
          try {
            const reply = await scope.command("invoke", {
              scope: scope.handle, native_input: JSON.stringify(payload),
            }, 6000, { ...hooks[0], close_event: true });
            if (reply.code !== 0 || reply.stdout.length)
              throw new Error("AW input event cleanup failed");
          } catch (error) {
            scope.failed = true;
            throw error;
          }
        }
      }
    },
    model: (stream) => producer.wrap(stream),
    ready() {
      if (agent.beforeToolCall !== before || agent.afterToolCall !== after)
        throw new Error("Pi callbacks replaced before readiness");
      publishReady(config);
    },
    async drain() {
      try { if (config.scope) await config.scope.drain(); }
      finally { active.clear(); checkedResults.clear(); producer?.clear(); }
    },
    dispose() {
      restoreCompact?.();
      managed = false;
      if (agent.beforeToolCall === before)
        agent.beforeToolCall = previousBefore;
      if (agent.afterToolCall === after) agent.afterToolCall = previousAfter;
      if (events && agent.processEvents === events) agent.processEvents = previousEvents;
      delete agent[installed];
      active.clear();
      checkedResults.clear();
      unsubscribe();
    },
  };
}
class WithheldResult extends Error {
  constructor() { super("AW post-tool check failed; result withheld by policy"); }
}
const installed = Symbol("aw.pi.installed");


export function publishReady(config = configuration()) {
      const temporary = `${config.ready_path}.${process.pid}.tmp`;
      try {
        writeFileSync(
          temporary,
          JSON.stringify({
            version: 1,
            adapter: "pi",
            pid: process.pid,
            token: config.ready_token,
            hooks: config.hooks.length,
          }),
          { mode: 0o600, flag: "wx" },
        );
        renameSync(temporary, config.ready_path);
      } finally {
        try {
          unlinkSync(temporary);
        } catch (error) {
          if (error.code !== "ENOENT") throw error;
        }
      }
}
