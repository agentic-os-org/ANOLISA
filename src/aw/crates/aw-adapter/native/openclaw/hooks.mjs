import { registerReload } from './reload.mjs';
import { opensToolEvent } from './tool-hooks.mjs';
import { execFile } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { renameSync, rmSync, write, writeFileSync } from 'node:fs';

const MAX_OUTPUT_BYTES = 1024 * 1024 + 64 * 1024;

function subscribed(config, group, name, mandatoryOnly = false) {
  const routes = config.toolSelectors?.[group];
  if (config.reloadable || !routes?.length || typeof name !== 'string' ||
      !name.trim() || Buffer.byteLength(name) > 512) return true;
  // Completion aliases need the adapter's policy_name normalization.
  if (group === 'after' && (name !== name.trim().toLowerCase() ||
      ['bash', 'apply-patch', 'cron'].includes(name))) return true;
  // Keep unknown actions fail-closed. Only an explicit report route is optional.
  const selected = mandatoryOnly ? routes.filter(route => route.onError !== 'report') : routes;
  return opensToolEvent(selected, name, 'openclaw');
}

function failure(api, handler, phase, error, toolName) {
  api.logger?.warn?.(`AW ${phase} hook failed: ${error.message}`);
  if (phase === 'before' && !subscribed(api.pluginConfig, 'before', toolName, true)) return;
  return phase !== 'after' && handler.onError === 'block'
    ? { block: true, blockReason: 'AW tool policy could not be evaluated' }
    : undefined;
}

const lifecycleHooks = {
  'session.start': 'session_start',
  'turn.stop': 'before_agent_finalize',
  'session.end': 'session_end',
};

function invokeEvent(api, handler, phase, event, context, completion, signal, close = false) {
  const config = api.pluginConfig;
  const envelopeHook = phase === 'compact.before' ? 'session_before_compact'
    : phase === 'input.submit' ? 'before_agent_run' : lifecycleHooks[phase];
  const awEvent = envelopeHook ? phase : phase === 'final' ? 'security.violation' : `tool.${phase}`;
  const failed = error => failure(api, handler, phase, error, event.toolName);
  let input;
  try {
    input = JSON.stringify(envelopeHook ? { hook: envelopeHook, ...event } : {
      hook: phase === 'before' ? 'before_tool_call' : phase === 'after' ? 'after_tool_call' : 'final_tool_result',
      event, context,
    });
    if (completion) input = JSON.stringify({ native_input: input, aw_openclaw_completion: completion });
  } catch (error) {
    return Promise.resolve(failed(error));
  }
  return new Promise((resolve) => {
    let inputError;
    let reply;
    const child = execFile(config.binary, [
      'hook', '--adapter', 'openclaw', '--binding', config.binding,
      '--event', awEvent,
      '--step', handler.step, '--on-error', handler.onError,
      ...(close ? ['--close-event', 'true'] : []),
    ], {
      encoding: 'utf8', timeout: close ? 2500 : handler.budgetMs + 2500,
      signal, killSignal: 'SIGKILL',
      maxBuffer: MAX_OUTPUT_BYTES,
      // Native commands retain the host's callback-time environment; structured
      // Providers still use the separate launch-time context pinned in AW.
      env: process.env,
    }, (error, stdout, stderr) => {
      // A broken diagnostic pipe must not emit an unhandled stream error.
      if (stderr) write(2, stderr, () => {});
      if (error || inputError) {
        reply = failed(inputError ?? error);
        return;
      }
      try {
        const value = stdout.trim() ? JSON.parse(stdout) : undefined;
        if (value !== undefined && (!value || typeof value !== 'object' || Array.isArray(value))) {
          throw new Error('AW native hook output must be a JSON object or empty');
        }
        reply = value;
      } catch (error) {
        reply = failed(error);
      }
    });
    child.once('close', () => resolve(reply));
    child.stdin.on('error', error => {
      inputError = error;
      child.kill('SIGKILL');
    });
    child.stdin.end(input);
  }).catch(failed);
}

function invoke(api, handler, before, event, context, completion) {
  return invokeEvent(api, handler, before ? 'before' : 'after', event, context, completion);
}

function registerFinalGate(api, handlers) {
  if (!handlers.length) return;
  if (typeof api.registerAgentToolResultMiddleware !== 'function') {
    throw Error('AW final result gate requires OpenClaw result middleware');
  }
  const modelGate = Symbol.for('aw.openclaw.modelGate');
  const patched = Symbol.for('aw.openclaw.finalPatched');
  const payloadGate = Symbol.for('aw.openclaw.payloadGate');
  const providerPatched = Symbol.for('aw.openclaw.providerPatched');
  // OpenClaw registers the plugin twice during Gateway startup. Both native
  // registries must bind the same result identities to the one Agent core gate.
  const pendingKey = Symbol.for('aw.openclaw.finalPending');
  const pending = globalThis[pendingKey] ??= new Map();
  const receiptsKey = Symbol.for('aw.openclaw.finalReceipts');
  const receipts = globalThis[receiptsKey] ??= new Map();
  const pendingKeyFor = (session, call) => JSON.stringify([session, call]);
  // shortcut: only the pinned punctuation rewrite is mapped; other rewrites need a new profile.
  const normalizedCall = id => id.replace(/[^a-zA-Z0-9]/g, '');
  const withheld = 'AW withheld the final tool result';
  const supported = result => Array.isArray(result?.content) && result.content.every(
    block => block?.type === 'text' && typeof block.text === 'string');
  const check = async (record, recordKey, id, toolName, result, signal) => {
    if (!record || record.ambiguous || !supported(result)) return false;
    const { event, context } = record;
    const nativeEvent = {
      phase: 'model', toolName, toolCallId: id, runId: context.runId,
      params: event.args ?? {}, result,
    };
    const nativeContext = { sessionId: context.sessionId, runId: context.runId };
    const cancellation = signal ? AbortSignal.any([signal, record.controller.signal]) : record.controller.signal;
    const live = () => !cancellation.aborted && pending.get(recordKey) === record;
    let active;
    let completed = false;
    try {
      for (const handler of handlers) {
        if (!live()) return false;
        active = handler;
        const reply = await invokeEvent(api, handler, 'final', nativeEvent, nativeContext, undefined, cancellation);
        if (!live() || !reply || reply.block === true) return false;
      }
      completed = true;
      return true;
    } finally {
      if (active && !completed) {
        await invokeEvent(api, active, 'final', nativeEvent, nativeContext, undefined, undefined, true);
      }
    }
  };
  api.registerAgentToolResultMiddleware((event, context) => {
    const id = event.toolCallId;
    if (typeof id !== 'string' || !id || !context.sessionId || !context.runId) return;
    // A repeated in-flight ID cannot be bound to one final message.
    const identity = pendingKeyFor(context.sessionId, id);
    receipts.delete(identity);
    receipts.delete(pendingKeyFor(context.sessionId, normalizedCall(id)));
    const previous = pending.get(identity);
    previous?.controller.abort();
    if (previous) pending.set(identity, { ...structuredClone({ event, context }), ambiguous: true, controller: new AbortController() });
    else if (pending.size >= 128) return;
    else pending.set(identity, { ...structuredClone({ event, context }), controller: new AbortController() });
  }, { runtimes: ['openclaw'] });
  globalThis[modelGate] = async (input, config, signal, normalize) => {
    const sourceMessages = structuredClone(input);
    // Transcript-only outputs have no native call identity at this boundary.
    const requireRoles = rows => {
      if (!Array.isArray(rows) || rows.some(row => !['user', 'assistant', 'toolResult'].includes(row?.role))) {
        throw Error('AW model result checkpoint cannot verify a transcript output');
      }
    };
    requireRoles(sourceMessages);
    const transformed = structuredClone(config.transformContext
      ? await config.transformContext(structuredClone(sourceMessages), signal) : sourceMessages);
    requireRoles(transformed);
    const messages = structuredClone(await config.convertToLlm(normalize(structuredClone(transformed))));
    const withoutTools = await config.convertToLlm(normalize(structuredClone(
      transformed.filter(message => message.role !== 'toolResult'))));
    const sessionId = config.sessionId;
    const modelApi = config.model.api;
    if (!globalThis[patched] || !globalThis[providerPatched] ||
        !globalThis[Symbol.for('aw.openclaw.streamPatched')] ||
        modelApi !== 'openai-completions' || !sessionId ||
        !Array.isArray(messages) || !Array.isArray(sourceMessages) ||
        !Array.isArray(transformed) || !Array.isArray(withoutTools)) {
      throw Error('AW model result checkpoint is unavailable');
    }
    if (withoutTools.some(message => message.role === 'toolResult') ||
        JSON.stringify(messages.filter(message => message.role !== 'toolResult')) !==
        JSON.stringify(withoutTools)) {
      throw Error('AW result conversion changed a non-tool model message');
    }
    // The verified converter filters messages; transformed user or assistant
    // content must still come from the original context in the same order.
    const original = sourceMessages.filter(message => message.role !== 'toolResult');
    let cursor = 0;
    for (const message of transformed.filter(item => item.role !== 'toolResult')) {
      const snapshot = JSON.stringify(message);
      while (cursor < original.length && JSON.stringify(original[cursor]) !== snapshot) cursor++;
      if (cursor === original.length) throw Error('AW context transform changed a model-visible message');
      cursor++;
    }
    const projected = messages.filter(message => message.role === 'toolResult');
    for (const source of sourceMessages.filter(message => message.role === 'toolResult')) {
      if (!projected.some(message => message.toolCallId === source.toolCallId && message.toolName === source.toolName)) {
        throw Error('AW model result projection changed a tool result identity');
      }
    }
    if (projected.some(message => !supported(message) || !message.toolCallId)) {
      throw Error('AW model result projection contains an unsupported result');
    }
    return messages;
  };
  globalThis[payloadGate] = async (params, sessionId, beforeParams, sourceMessages, modelApi, encodeBody, signal) => {
    // The transport receives this owned snapshot after asynchronous policy checks.
    [params, beforeParams, sourceMessages] = structuredClone([params, beforeParams, sourceMessages]);
    if (encodeBody) {
      const encoded = await encodeBody(params);
      if (!(encoded.body instanceof Uint8Array)) throw Error('AW provider body encoding is unsupported');
      params = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(encoded.body));
    }
    const beforeMessages = beforeParams?.messages;
    if (!globalThis[patched] || !globalThis[providerPatched] ||
        !globalThis[Symbol.for('aw.openclaw.streamPatched')] ||
        modelApi !== 'openai-completions' || !sessionId ||
        !Array.isArray(params?.messages) || !Array.isArray(beforeMessages) ||
        !Array.isArray(sourceMessages)) {
      throw Error('AW provider payload checkpoint is unavailable');
    }
    const toolMessages = rows => rows.filter(message => message.role === 'tool');
    const otherMessages = rows => rows.filter(message => message.role !== 'tool');
    if (JSON.stringify({ ...params, messages: null }) !==
        JSON.stringify({ ...beforeParams, messages: null })) {
      throw Error('AW provider request changed non-message payload fields');
    }
    const sourceResults = sourceMessages.filter(message => message.role === 'toolResult');
    const toolShape = message => ({ ...message, content: null });
    if (JSON.stringify(otherMessages(params.messages)) !== JSON.stringify(otherMessages(beforeMessages)) ||
        JSON.stringify(toolMessages(params.messages).map(toolShape)) !==
        JSON.stringify(toolMessages(beforeMessages).map(toolShape)) ||
        toolMessages(params.messages).length !== sourceResults.length) {
      throw Error('AW provider request changed a model message identity');
    }
    const seen = new Set();
    const checked = [];
    let sourceIndex = 0;
    for (const message of params.messages) {
      if (message.role !== 'tool') { checked.push(() => message); continue; }
      const id = message.tool_call_id;
      const source = sourceResults[sourceIndex++];
      if (typeof id !== 'string' || !id || seen.has(id) ||
          normalizedCall(source.toolCallId) !== normalizedCall(id)) {
        throw Error('AW provider request has an ambiguous tool result');
      }
      seen.add(id);
      const identity = pendingKeyFor(sessionId, source.toolCallId);
      const candidates = pending.has(identity) ? [identity] : [...pending].filter(([, value]) =>
        value.context.sessionId === sessionId && value.event?.toolName === source.toolName &&
        normalizedCall(value.event.toolCallId) === source.toolCallId).map(([key]) => key);
      const recordKey = candidates.length === 1 ? candidates[0] : undefined;
      const record = recordKey ? pending.get(recordKey) : undefined;
      const digest = createHash('sha256').update(JSON.stringify(message.content)).digest('hex');
      const receipt = receipts.get(identity);
      const cached = !record && receipt?.digest === digest &&
        receipt.toolName === source.toolName && receipt.isError === (source.isError === true);
      let allow = cached;
      if (!allow && record && !record.ambiguous &&
          record.event.toolName === source.toolName && typeof message.content === 'string') {
        try {
          allow = await check(record, recordKey, source.toolCallId, source.toolName, {
            content: [{ type: 'text', text: message.content }],
            isError: source.isError === true,
          }, signal);
        } catch (error) {
          api.logger?.warn?.(`AW provider payload check failed: ${error.message}`);
        }
      }
      const collisions = candidates.map(key => [key, pending.get(key)]);
      checked.push(() => {
        // A later check can yield to teardown or a new native invocation.
        const current = record && pending.get(recordKey) === record;
        allow &&= cached ? receipts.get(identity) === receipt : current;
        if (current) pending.delete(recordKey);
        if (candidates.length > 1) for (const [key, value] of collisions) {
          if (pending.get(key) === value) pending.delete(key);
        }
        const delivered = allow ? message : { ...message, content: withheld };
        if (current) {
          if (receipts.size >= 1024) receipts.delete(receipts.keys().next().value);
          receipts.set(identity, {
            digest: createHash('sha256').update(JSON.stringify(delivered.content)).digest('hex'),
            toolName: source.toolName, isError: source.isError === true,
          });
        }
        return delivered;
      });
    }
    return { ...params, messages: checked.map(deliver => deliver()) };
  };
  api.on('session_end', (event, context) => {
    const sessionId = context.sessionId ?? event.sessionId;
    for (const [id, record] of pending) {
      if (record?.context.sessionId === sessionId) {
        record.controller.abort();
        pending.delete(id);
      }
    }
    for (const id of receipts.keys()) {
      if (JSON.parse(id)[0] === sessionId) receipts.delete(id);
    }
  });
  api.on('gateway_stop', () => {
    for (const record of pending.values()) record.controller.abort();
    pending.clear();
    receipts.clear();
    globalThis[modelGate] = async () => { throw Error('AW model result gate was disposed'); };
    globalThis[payloadGate] = async () => { throw Error('AW provider payload gate was disposed'); };
  });
}

function prepareBeforeGuard(api, handlers, getRunner) {
  if (!handlers.some(handler => handler.onError === 'block') || typeof getRunner !== 'function') return {};
  // Gateway and embedded Agent registries share one native runner and binding.
  const states = globalThis[Symbol.for('aw.openclaw.beforeInputGuard')] ??= new Map();
  const binding = api.pluginConfig.binding;
  if (!states.has(binding)) {
    if (states.size >= 16) throw Error('AW OpenClaw tool guard binding capacity exceeded');
    states.set(binding, { checks: new Map(), installations: new WeakMap() });
  }
  const { checks, installations } = states.get(binding);
  const identity = (event, context) => {
    const values = [context?.sessionId, context?.runId ?? event.runId,
      event.toolCallId ?? context?.toolCallId, event.toolName];
    return values.every(value => typeof value === 'string' && value && Buffer.byteLength(value) <= 512)
      ? JSON.stringify(values) : undefined;
  };
  const checked = (event, context, reply) => {
    if (!subscribed(api.pluginConfig, 'before', event.toolName, true)) return;
    const key = identity(event, context);
    if (!key) throw Error('AW cannot bind the checked OpenClaw tool input');
    if (!checks.has(key) && checks.size >= 1024) throw Error('AW OpenClaw tool guard capacity exceeded');
    const params = reply?.params !== undefined ? reply.params : checks.get(key)?.params ?? event.params;
    checks.set(key, { original: event.params, params });
  };
  const admit = async () => {
    const runner = getRunner();
    if (!runner || typeof runner.runBeforeToolCall !== 'function')
      throw Error('AW OpenClaw final input guard requires the native hook runner');
    if (installations.has(runner)) return;
    const original = runner.runBeforeToolCall;
    const wrapped = async function(event, context, ...rest) {
      if (!subscribed(api.pluginConfig, 'before', event.toolName, true))
        return Reflect.apply(original, this, [event, context, ...rest]);
      const key = identity(event, context);
      try {
        const result = await Reflect.apply(original, this, [event, context, ...rest]);
        if (result?.block === true) return result;
        const approved = key && checks.get(key);
        const params = result?.params ?? event.params;
        // An earlier native approval retains the original input; otherwise only
        // the exact AW result is authorized for subsequent native dispatch.
        if (!approved || ![approved.original, approved.params]
          .some(candidate => JSON.stringify(params) === JSON.stringify(candidate))) return {
          ...result, params, block: true,
          blockReason: 'Tool input changed after AW policy checks',
        };
        return result;
      } finally {
        if (key) checks.delete(key);
      }
    };
    runner.runBeforeToolCall = wrapped;
    installations.set(runner, { original, wrapped });
  };
  api.on('gateway_stop', () => {
    checks.clear();
    const runner = getRunner();
    const installed = runner && installations.get(runner);
    if (installed && runner.runBeforeToolCall === installed.wrapped)
      runner.runBeforeToolCall = installed.original;
    if (runner) installations.delete(runner);
    states.delete(binding);
  });
  return { checked, admit };
}

function ready(api, count, degraded, admit) {
  const receipt = api.pluginConfig.ready;
  const publish = () => {
    const temporary = `${receipt.path}.${process.pid}.${randomUUID()}.tmp`;
    try {
      writeFileSync(temporary, JSON.stringify({
        version: 1, adapter: 'openclaw', token: receipt.token,
        pid: process.pid, hooks: count, ...(degraded ? { degraded } : {}),
      }) + '\n', { mode: 0o600, flag: 'wx' });
      renameSync(temporary, receipt.path);
    } finally {
      rmSync(temporary, { force: true });
    }
  };
  api.on('gateway_start', admit ? async () => { await admit(); publish(); } : publish);
}

export function register(api, sanitizeToolResult, getRunner) {
  const config = api.pluginConfig;
  if (!config?.binary || !config.binding || !config.ready?.path || !config.ready.token) {
    throw new Error('AW requires a callback binary, binding and readiness receipt');
  }
  const beforeGuard = prepareBeforeGuard(api,
    config.reloadable ? [{ onError: 'block' }] : config.hooks.before, getRunner);
  if (config.reloadable) {
    if (config.hooks.final?.length) throw Error('AW final result gate does not cover reloadable Gateway');
    const admit = registerReload(api, invoke, beforeGuard.checked);
    ready(api, 2, undefined, async () => {
      await admit();
      await beforeGuard.admit?.();
    });
    return;
  }
  let count = 0;
  let degraded;
  for (const [group, hook] of [['before', 'before_tool_call'], ['after', 'after_tool_call']]) {
    const handlers = config.hooks[group];
    if (group === 'after' && handlers.some(handler => handler.replaceResult)) {
      const replacements = handlers.filter(handler => handler.replaceResult);
      const observers = handlers.filter(handler => !handler.replaceResult);
      const snapshots = new Map();
      const key = (event, context) => JSON.stringify([context.sessionId, context.runId ?? event.runId, event.toolCallId]);
      if (typeof api.registerAgentToolResultMiddleware === 'function') {
        api.registerAgentToolResultMiddleware(async (event, context) => {
          try {
            const normalized = { ...event, params: event.args };
            const snapshot = JSON.stringify({ hook: 'after_tool_call', event: normalized, context });
            const completion = observers.length ? { phase: 'replacement', snapshot } : undefined;
            // Never compress a result whose original observation cannot be retained.
            // The callback frame carries both native views within the existing limit.
            if (observers.length && (snapshots.size >= 32 || Buffer.byteLength(JSON.stringify({
              native_input: snapshot, aw_openclaw_completion: completion,
            })) > 1024 * 1024)) {
              api.logger?.warn?.('AW compression skipped: completion snapshot limit');
              return undefined;
            }
            const original = observers.length ? sanitizeToolResult(event.result) : undefined;
            if (observers.length) snapshots.set(key(event, context), { snapshot, original });
            // Every callback must bind the same snapshot. Only the final
            // callback releases the result retained by the Service.
            let reply;
            for (const handler of replacements) {
              reply = await invoke(api, handler, false, normalized, context, completion);
            }
            if (reply && Object.hasOwn(reply, 'aw_replacement')) return { result: reply.aw_replacement };
            return undefined;
          } catch (error) { return failure(api, replacements.at(-1), 'after', error); }
        }, { runtimes: ['openclaw'] });
      } else {
        degraded = 'result_middleware_unavailable';
        api.logger?.warn?.('AW result replacement unavailable: OpenClaw tool-result middleware missing');
      }
      if (observers.length) {
        api.on(hook, async (event, context) => {
          const entry = snapshots.get(key(event, context));
          snapshots.delete(key(event, context));
          const original = entry ? { ...event, result: entry.original } : event;
          for (const handler of observers) {
            await invoke(api, handler, false, original, context,
              entry ? { phase: 'observation', snapshot: entry.snapshot } : undefined);
          }
        });
        // Completion can be suppressed by native cancellation or run teardown.
        api.on('session_end', (event, context) => {
          for (const saved of snapshots.keys()) {
            const [session] = JSON.parse(saved);
            if (session === (context.sessionId ?? event.sessionId)) snapshots.delete(saved);
          }
        });
        api.on('gateway_stop', () => snapshots.clear());
      }
      count += handlers.length;
      continue;
    }
    for (const handler of handlers) {
      // Without replacement, each step retains native scheduling.
      // Before hooks also retain native terminal block short-circuiting.
      if (handler.replaceResult) throw new Error('AW result replacement requires an after hook');
      api.on(hook, async (event, context) => {
        if (!subscribed(config, group, event.toolName)) return;
        const reply = await invoke(api, handler, group === 'before', event, context);
        if (group === 'before') beforeGuard.checked?.(event, context, reply);
        return reply;
      });
      count += 1;
    }
  }
  const submissions = config.hooks['input.submit'] ?? [];
  if (submissions.length) {
    // The foreground Gateway has one fixed policy. Model fallbacks may replay
    // the same user submission while its first check is still in flight.
    const decisions = new Map();
    const digestText = text => createHash('sha256').update(JSON.stringify(text)).digest('hex');
    // OpenClaw 2026.9.6 resolveFallbackRetryPrompt adds this prelude when a
    // different model retries the same input in a session with history.
    const retryPrelude = '[Retry after the previous model attempt failed or timed out]\n\n';
    const evaluate = async input => {
      for (const handler of submissions) {
        const reply = await invokeEvent(api, handler, 'input.submit', input);
        if (reply?.block === true)
          return { outcome: 'block', reason: reply.blockReason ?? 'Input blocked by AW policy' };
      }
      return { outcome: 'pass' };
    };
    api.on('before_agent_run', ({ prompt }, { sessionId, runId, trigger, inputProvenance, modelProviderId, modelId }) => {
      if (trigger !== 'user' || (inputProvenance && inputProvenance.kind !== 'external_user')) return { outcome: 'pass' };
      const input = { session_id: sessionId, run_id: runId, trigger, prompt };
      if (![sessionId, runId].every(id => typeof id === 'string' && id.trim() && Buffer.byteLength(id) <= 512)
          || typeof prompt !== 'string') return evaluate(input);
      const key = JSON.stringify([sessionId, runId]);
      const digest = digestText(prompt);
      const previous = decisions.get(key);
      if (previous) {
        const switchedModel = modelId && modelProviderId &&
          (previous.modelId !== modelId || previous.modelProviderId !== modelProviderId);
        if (previous.digest === digest || (switchedModel && prompt.startsWith(retryPrelude) &&
            previous.digest === digestText(prompt.slice(retryPrelude.length)))) return previous.decision;
        return { outcome: 'block', reason: 'Input changed during the same OpenClaw run' };
      }
      const decision = evaluate(input);
      // The Service admits at most 1,024 legacy event identities per binding.
      // Leave additional requests to its configured error handling.
      if (decisions.size < 1024) {
        decisions.set(key, { digest, modelId, modelProviderId, decision });
      }
      return decision;
    });
    api.on('gateway_stop', () => decisions.clear());
    count += submissions.length;
  }
  const compactions = config.hooks['compact.before'] ?? [];
  if (compactions.length) {
    // The direct coordinator allocates one prepared runtime per request.
    // Thinking retries create new sessions and model fallbacks copy params,
    // but both retain this same owner. Never group by a session or run ID.
    const clients = new WeakMap();
    const observed = new WeakSet();
    const key = Symbol.for('aw.openclaw.compact');
    const observer = {
      bindClient(session, owner, sessionId, trigger, runId) {
        if (!owner || typeof owner !== 'object' || typeof sessionId !== 'string' || !sessionId.trim()) return;
        clients.set(session, { owner, sessionId, trigger, runId });
      },
      async selected(session, preparation) {
        const client = clients.get(session);
        if (!client || observed.has(client.owner)) return;
        const { messagesToSummarize, turnPrefixMessages } = preparation;
        if (!messagesToSummarize?.length && !turnPrefixMessages?.length) return;
        observed.add(client.owner);
        const trigger = client.trigger === 'manual' ? 'manual'
          : ['budget', 'overflow', 'timeout_recovery'].includes(client.trigger) ? 'automatic' : 'unknown';
        const report = { session_id: client.sessionId, compaction: { id: randomUUID(), trigger } };
        if (trigger === 'automatic' && typeof client.runId === 'string' && client.runId.trim())
          report.turn_id = client.runId;
        for (const handler of compactions) {
          try { await invokeEvent(api, handler, 'compact.before', report); }
          catch (error) { failure(api, handler, 'compact.before', error); }
        }
      },
    };
    globalThis[key] = observer;
    api.on('gateway_stop', () => {
      if (globalThis[key] === observer) delete globalThis[key];
    });
    count += compactions.length;
  }
  for (const [event, native] of Object.entries(lifecycleHooks)) {
    const handlers = config.hooks[event];
    if (!handlers?.length) continue;
    api.on(native, async (payload, context) => {
      const sessionId = payload.sessionId ?? context.sessionId;
      if (typeof sessionId !== 'string' || !sessionId ||
          (payload.sessionId && context.sessionId && payload.sessionId !== context.sessionId)) {
        return;
      }
      const report = { session_id: sessionId };
      if (event === 'turn.stop') {
        const turn = payload.turnId ?? payload.runId ?? context.runId;
        if (typeof turn !== 'string' || !turn || payload.stopHookActive === true) return;
        report.turn_id = turn;
        report.reason = 'stop_requested';
      } else if (event === 'session.end') {
        report.reason = payload.reason ?? 'unknown';
      }
      for (const handler of handlers)
        await invokeEvent(api, handler, event, report, undefined);
    });
    count += handlers.length;
  }
  registerFinalGate(api, config.hooks.final ?? []);
  count += config.hooks.final?.length ?? 0;
  ready(api, count, degraded, beforeGuard.admit);
}
