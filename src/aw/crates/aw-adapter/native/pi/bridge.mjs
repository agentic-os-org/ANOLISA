/** Compose AW with Pi's installed callbacks, preserving native permission and result semantics. */
import { callbackFailure, enforcesTool, opensToolEvent, protectsResult, requiresBefore, resultInputJson, selectsTool } from "./tool-hooks.mjs";
import { NativeInputLimit, run } from "./transport.mjs";
import { observeCompaction } from "./compaction.mjs";
import { validateRoutes } from "./routes.mjs";
export { validateRoutes } from "./routes.mjs";
import { checkedModelStream } from "./model.mjs";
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

function observes(routes, name) {
  const shadow = routes[0]?.shadow;
  return !!shadow && selected(shadow, name);
}

export function selected(hook, name) {
  return selectsTool(hook, name, "pi");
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
      (hook.event !== "tool.after" || (hook.on_error !== "withhold_result" && hook.step !== config.replacement_step) ||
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
      (typeof runner?.hasHandlers !== "function" || typeof runner.emit !== "function"))
    throw new Error("AW compact.before requires Pi extension dispatch");
  const previousBefore = agent.beforeToolCall;
  const previousAfter = agent.afterToolCall;
  const active = new Map();
  const checkedResults = new Map();
  const beforeRoutes = config.hooks.filter(
    (hook) => hook.event === "tool.before",
  );
  const askRoutes = beforeRoutes.filter(hook => hook.ask);
  const inputRoute = beforeRoutes.find(hook => hook.replace_input);
  const afterRoutes = config.hooks.filter(
    (hook) => hook.event === "tool.after",
  );
  const protects = (hook, name) => protectsResult(hook, name, "pi", config.replacement_step);
  const protectsTool = name => afterRoutes.some(hook => protects(hook, name));
  const strict = afterRoutes.some(hook => hook.on_error === "withhold_result");
  const cooperative = scope?.attached !== undefined;
  const explicit = config.explicit_hooks === true;
  const requiredBefore = name => beforeRoutes.some(hook => requiresBefore(hook, name, "pi"));
  // A result policy binds effective arguments after native preparation.
  const producer = scope ? modelProducer(scope, askRoutes.length > 0, name =>
    !cooperative || beforeRoutes.some(hook => enforcesTool(hook, name, "pi")),
    name => !explicit || requiredBefore(name)
  ) : null;
  const previousEvents = agent.processEvents;
  if (strict && !cooperative && typeof previousEvents !== "function")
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
        if (directive.aw_withheld) { withhold ||= hook.assurance !== "best_effort"; continue; }
        if (Object.hasOwn(directive, "aw_replacement"))
          return withhold ? { withhold: true } : { replacement: directive.aw_replacement, paired: directive.paired };
        if (directive.block)
          return {
            block: true,
            reason: directive.reason ?? "Blocked by AW policy",
          };
      } catch (error) {
        process.stderr.write(`AW ${hook.event} step ${hook.step} failed; cause=${callbackFailure(error)}; on_error=${hook.on_error}\n`);
        if (hook.event === "tool.after") {
          signal?.throwIfAborted();
          scope?.checkExecution();
          // Finish the ordered event even after one callback failed.
          if (protects(hook, payload.tool_call.name)) withhold = true;
          continue;
        }
        signal?.throwIfAborted();
        scope?.checkExecution();
        // An unmatched callback may only be opening the event for a shadow
        // or a later mandatory step. Keep walking the ordered callbacks.
        if (!enforcesTool(hook, payload.tool_call.name, "pi")) continue;
        if (scope && !cooperative) throw new Error("AW managed task stopped after a callback failure");
        if (requiresBefore(hook, payload.tool_call.name, "pi")) {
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
    // Pi retains validated args for execution, including while it prepares parallel calls.
    const view = checked ? { ...context, args: structuredClone(context.args) } : context;
    let result;
    try { result = await previousBefore.call(agent, view, signal); }
    catch (error) {
      if (!scope || signal?.aborted) throw error;
      if (cooperative) throw new NativeCallbackFailure("Native pre-tool callback failed", { cause: error });
      scope.checkExecution();
      return { block: true, reason: "Native pre-tool callback failed" };
    }
    if (!checked || result?.block || isDeepStrictEqual(view.args, context.args)) return result;
    return { block: true, reason: "Native callback changed checked arguments" };
  };
  let before = async function (context, signal) {
    config.scope?.checkExecution();
    const raw = producer?.claim(context);
    const toolName = identifier(context.toolCall.name, "tool name");
    const checkBefore = opensToolEvent(beforeRoutes, toolName, "pi");
    const checkAfter = opensToolEvent(afterRoutes, toolName, "pi");
    const protectedResult = afterRoutes.some(hook => !hook.assurance && protects(hook, toolName));
    const enforceBefore = beforeRoutes.some(hook => cooperative || hook.assurance
      ? requiresBefore(hook, toolName, "pi")
      : enforcesTool(hook, toolName, "pi"));
    const needsPolicy = protectedResult || enforceBefore;
    if (scope?.unknownPolicy || (scope?.attached === false && needsPolicy) ||
        (cooperative && protectedResult && typeof previousEvents !== "function"))
      return { block: true, reason: "AW tool policy unavailable" };
    const rewrite = inputRoute && selected(inputRoute, toolName);
    const postPermission = rewrite && inputRoute.post_permission === true;
    const approval = askRoutes.some(hook => selected(hook, toolName));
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
    if (context.toolCall.id !== call || context.toolCall.name !== toolName)
      throw new Error("Pi tool identity changed during preparation");
    if (active.has(call))
      throw new Error("Duplicate in-flight Pi tool call id");
    if (active.size >= (config.scope?.invocationLimit ?? 512)) {
      if (explicit && !enforceBefore) return original;
      throw new Error("AW Pi in-flight tool capacity exceeded");
    }
    // A selected event must submit its complete ordered step list to the Service.
    const unchecked = () => {
      if (needsPolicy) return { block: true, reason: "AW tool policy unavailable" };
      active.set(call, { object: context.toolCall, name: toolName, checkAfter });
      return original;
    };
    // Native permission may have awaited while the attachment was retired.
    if (scope?.attached === false) return unchecked();
    if (!checkBefore && !checkAfter) {
      if (scope && !cooperative && !explicit) await scope.validate();
      return unchecked();
    }
    let encoded;
    try { encoded = JSON.stringify(wireInput ?? context.args); }
    catch { /* Unsupported native arguments cannot enter the invocation ledger. */ }
    const oversized = async () => {
      signal?.throwIfAborted();
      if (observes(beforeRoutes, toolName) || observes(afterRoutes, toolName))
        process.stderr.write("AW shadow evaluation skipped: unrepresentable Pi arguments\n");
      if (enforceBefore) return { block: true, reason: "AW could not encode bounded tool arguments" };
      if (scope && !explicit) {
        await scope.validate();
        scope.checkExecution();
      }
      signal?.throwIfAborted();
      if (scope?.attached === false) return unchecked();
      active.set(call, { object: context.toolCall, name: toolName, checkAfter });
      return original;
    };
    if (!checkBefore && !approval) encoded = resultInputJson(encoded, afterRoutes);
    if (!encoded || Buffer.byteLength(encoded) > 1024 * 1024) return oversized();
    const identity = {
      invocation_id: scope ? call : randomUUID(),
      session_id: sessionId,
      tool_call: { id: call, name: toolName, input: wireInput ?? JSON.parse(encoded) },
    };
    if (scope) {
      try { await scope.register(identity.invocation_id, identity.tool_call.name, identity.tool_call.input); }
      catch (error) {
        if (error instanceof NativeInputLimit) return oversized();
        if (!cooperative) {
          if (explicit && !needsPolicy) return unchecked();
          throw error;
        }
        signal?.throwIfAborted();
        scope.checkExecution();
        scope.retire();
        return unchecked();
      }
    }
    const denied = await evaluate(
      checkBefore ? beforeRoutes : [],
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
    if (config.scope && !approval && (!explicit || enforceBefore)) await config.scope.validate();
    if (scope?.attached === false && needsPolicy)
      return { block: true, reason: "AW tool policy unavailable" };
    active.set(call, { identity, object: context.toolCall, name: toolName, checkAfter });
    return original;
  };
  let after = async function (context, signal) {
    config.scope?.checkExecution();
    const entry = active.get(context.toolCall.id);
    const identity = entry?.identity;
    if (scope && (entry ? entry.object !== context.toolCall || entry.name !== context.toolCall.name
      : !explicit))
      throw new Error("AW rejected a stale Pi completion object");
    if (!entry) {
      process.stderr.write("AW tool.after skipped: completed call lacks preparation identity\n");
      if (protectsTool(context.toolCall.name))
        throw new WithheldResult();
      return await previousAfter?.call(agent, context, signal);
    }
    try {
      let original;
      try { original = await previousAfter?.call(agent, context, signal); }
      catch (error) {
        if (signal?.aborted) throw error;
        if (protectsTool(entry.name))
          throw new WithheldResult();
        if (!scope) throw error;
        throw new NativeCallbackFailure("Native post-tool callback failed", { cause: error });
      }
      if (!entry.checkAfter) return original;
      if (!identity) {
        process.stderr.write("AW tool.after skipped: could not encode bounded tool arguments\n");
        if (protectsTool(entry.name))
          throw new WithheldResult();
        return original;
      }
      return await complete(context, signal, identity, original);
    } finally {
      active.delete(context.toolCall.id);
      if (scope && identity) {
        try { await scope.finish(identity.invocation_id); }
        catch (error) {
          signal?.throwIfAborted();
          if (!explicit || protectsTool(entry.name)) throw error;
          if (cooperative) scope.retire();
          process.stderr.write("AW optional Pi completion cleanup unavailable\n");
        }
      }
    }
  };
  const complete = async (context, signal, identity, original) => {
    let result, response, checked;
    try {
      result = { ...context.result };
      for (const key of ["content", "details", "usage", "terminate"]) {
        result[key] = original?.[key] ?? result[key];
      }
      // Pi drops stale structured output when a native callback replaces content.
      const structuredContent = original?.structuredContent ??
        (original?.content ? undefined : result.structuredContent);
      if (structuredContent === undefined) delete result.structuredContent;
      else result.structuredContent = structuredContent;
      const isError = original?.isError ?? context.isError;
      response = { ...result, isError };
      if (afterRoutes.some(hook => hook.on_error === "withhold_result" && selected(hook, identity.tool_call.name))) {
        // Reject uncloneable native results and deliver only the JSON fields
        // visible to the Provider, including when the check returns no override.
        checked = JSON.parse(JSON.stringify(structuredClone(response)));
      }
    } catch {
      process.stderr.write("AW tool.after could not snapshot the native result\n");
      if (protectsTool(identity.tool_call.name)) throw new WithheldResult();
      return original;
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
    const guarded = (callback, preparing) => async (context, signal) => {
      try { return await callback(context, signal); }
      catch (error) {
        if (error instanceof NativeCallbackFailure) throw error.cause;
        if (cooperative && !(error instanceof WithheldResult)) {
          signal?.throwIfAborted();
          scope.checkExecution();
          scope.retire();
          if (preparing) return { block: true, reason: "AW tool preparation failed" };
          throw new WithheldResult();
        }
        if (!(error instanceof WithheldResult)) { config.scope.failed = true; agent.abort(); }
        throw error;
      }
    };
    before = guarded(before, true);
    after = guarded(after);
  }
  let managed = true;
  const gateResults = (strict || config.replacement_step != null) && typeof previousEvents === "function";
  const events = gateResults ? async function (event) {
    if (managed && event.type === "tool_execution_update") {
      const name = active.get(event.toolCallId)?.name ?? event.toolName;
      if (!name || protectsTool(name)) return;
    }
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
        process.stderr.write(`AW ${event}/${hook.step} failed; cause=${callbackFailure(error)}\n`);
      }
    }
  }
  const restoreCompact = observeCompaction(session, lifecycle["compact.before"], observeLifecycle);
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
            process.stderr.write(`AW input.submit/${hook.step} failed; cause=${callbackFailure(error)}; on_error=${hook.on_error}\n`);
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
            if (cooperative) scope.retire();
            else {
              scope.failed = true;
              throw error;
            }
          }
        }
      }
    },
    model(stream) {
      const hooks = config.hooks.filter(hook => hook.event === "model.before_request");
      if (!hooks.length) return producer.wrap(stream);
      const sessionId = () => identifier(session.sessionManager.getSessionId(), "session id");
      return producer.wrap(checkedModelStream(stream, scope, sessionId, async (payload, signal) => {
        for (const hook of hooks) {
          const directive = await invoke(config, hook, payload, signal);
          if (directive.block) return false;
        }
        return true;
      }));
    },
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
class NativeCallbackFailure extends Error {}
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
