/** Execute an admitted profile call and release it when its work settles. */
import { randomUUID } from "node:crypto";
import { addAbortListener } from "node:events";
import { types } from "node:util";
import { currentExecutionContext, runToolExecution } from "./execution-context.mjs";
import {
  fieldValue,
  parseFieldPath,
  readField,
  replaceField,
  writeField,
} from "./profile-eval.mjs";
import { SourceDenied, DEFAULT_MAX_STREAM_ITEMS } from "./sources.mjs";
import {
  DEFAULT_MAX_STREAM_BYTES,
  SourceResultWithheld,
  applyStreamResult,
  applyToolResult,
  isLazyResult,
  isolateStrictValue,
  jsonEncodedBytes,
  streamCollector,
} from "./source-mutation.mjs";
import {
  isAbortReason,
  jsonEqual,
  matchesTool,
  nativeAwaitable,
  snapshotToolInput,
  toolExecuted,
  validateIdentity,
} from "./source-helpers.mjs";
import { AwError } from "./transport.mjs";

// A structured clone cannot carry a Task. Only this dispatch can issue a
// single-use reference to the binding just confirmed by the worker.
const workerBindings = new WeakMap();

export function takeWorkerBinding(token) {
  const binding = workerBindings.get(token);
  workerBindings.delete(token);
  return binding;
}

function withNativeCause(restore, native) {
  const seen = new Set([restore]);
  let tail = restore;
  try {
    while (tail != null && (typeof tail === "object" || typeof tail === "function")) {
      const next = tail.cause;
      if (next === undefined || seen.has(next)) break;
      if (Object.is(next, native)) return restore;
      seen.add(next);
      tail = next;
    }
    Object.defineProperty(tail, "cause", {
      value: native, writable: true, enumerable: false, configurable: true,
    });
    return restore;
  } catch {
    // A frozen or primitive tail cannot carry the original tool failure.
    const combined = new AggregateError(
      [restore, native],
      restore instanceof Error && restore.message ? restore.message : "thread marker restoration failed",
      { cause: native },
    );
    return new AwError("source_result_processing_failed", { cause: combined });
  }
}

function runMarkedTool(context, binding, options, invoke) {
  const { sessionId, identity, signal } = context;
  const { threadCarrier, sessionEpoch } = options;
  let task = binding.task;
  if (!task) {
    const verified = binding.dispatch(["threadBinding", identity.taskId], { signal, sync: true });
    if (binding.scope.fallback) return runToolExecution({}, invoke);
    if (!verified) throw new AwError("tid_carrier_session_unacknowledged");
    task = {};
    workerBindings.set(task, verified);
  }
  let entered = false;
  let nativeFailure;
  let nativeResult;
  try {
    const epoch = typeof sessionEpoch === "function"
      ? sessionEpoch(sessionId)
      : sessionEpoch;
    if (types.isPromise(epoch)) {
      Promise.prototype.then.call(epoch, undefined, () => {});
      throw new AwError("tid_carrier_binding_mismatch");
    }
    signal?.throwIfAborted();
    return threadCarrier.runToolSync(task, sessionId, epoch, () => {
      entered = true;
      try {
        nativeResult = invoke();
        return nativeResult;
      } catch (error) {
        nativeFailure = { error };
        throw error;
      }
    });
  } catch (error) {
    if (!entered || (nativeFailure && Object.is(error, nativeFailure.error))) throw error;
    if (nativeFailure) throw toolExecuted(withNativeCause(error, nativeFailure.error));
    try {
      const close = isLazyResult(nativeResult) && nativeResult.return;
      if (typeof close === "function") {
        const step = Reflect.apply(close, nativeResult, []);
        if (typeof step?.then === "function") context.pendingCleanup = Promise.resolve(step);
        else if (step?.done === false) context.cleanupError = new AwError("source_cleanup_unconfirmed");
      }
    } catch {
      // Iterator cleanup must not replace the carrier failure.
    }
    throw toolExecuted(error);
  } finally {
    workerBindings.delete(task);
  }
}

function beforeOptions(context) {
  return { sessionId: context.sessionId, callId: context.callId };
}

// Keep both the wire value and its native representation through all Hook waits.
function checkedField(binding, context) {
  const raw = fieldValue(binding, context);
  const value = readField(binding, context, raw);
  const json = binding.codec === "json";
  const object = json && value !== null && typeof value === "object";
  const { root, parts } = parseFieldPath(binding.from);
  if (
    root === "receiver" &&
    (object || (parts.length && context.target.call !== "sync"))
  )
    throw new AwError("source_input_isolation_required");
  function verify() {
    const current = fieldValue(binding, context);
    const matches = json
      ? jsonEqual(value, readField(binding, context, current))
      : Object.is(raw, current);
    if (!matches) throw new AwError("source_input_mutated");
  }
  function prepare() {
    verify();
    if (root === "arg" && (object || parts.length))
      context.args = writeField(binding, context, json ? value : raw, "arg");
  }
  return { raw, value, verify, prepare };
}

function* before(context) {
  const {
    hooks,
    target: { fields },
  } = context;
  // A lazy iterator can suspend between next() and the first Hook.
  context.verifyEntry?.();
  const options = { sessionId: context.sessionId };
  if (hooks.has("tool.before") || hooks.has("permission.request") || hooks.has("tool.after")) {
    context.name = validateIdentity(readField(fields.tool_name, context));
    context.mappedCallId = readField(fields.call_id, context);
    context.callId = validateIdentity(context.mappedCallId ?? randomUUID());
  }
  if (hooks.has("session.start")) yield ["sessionStart", options];
  if (hooks.has("input.submit")) {
    const prompt = checkedField(fields.prompt, context);
    context.preparePrompt = prompt.prepare;
    yield ["submit", prompt.value, { ...options, turnId: context.turnId }];
  }
  if (context.name !== undefined) {
    if (hooks.has("tool.after")) {
      const after = context.routes.hooks.filter(
        (hook) =>
          hook.event === "tool.after" &&
          matchesTool(hook.event_tools, context.name) &&
          matchesTool(hook.step_tools, context.name),
      );
      context.withholdOnError = after.some((hook) => hook.on_error === "withhold_result");
      context.strictAfter = context.withholdOnError ||
        after.some((hook) => hook.protects_result === true || (hook.replace_result && hook.assurance !== "best_effort"));
    }
    const binding = fields.input;
    const checked = hooks.has("tool.before") || hooks.has("permission.request")
      ? checkedField(binding, context)
      : undefined;
    const projected = checked ? checked.value : readField(binding, context);
    function toolInput(value) {
      if (binding.optional)
        return value === undefined ? {} : snapshotToolInput(value);
      return snapshotToolInput(
        typeof value === "string" ? { text: value } : value,
      );
    }
    context.input = binding ? toolInput(projected) : {};
    function gateOptions(event) {
      const options = beforeOptions(context);
      if (context.routes.events?.[event]?.approval_timeout_ms) {
        options.verifyNative = checked.verify;
      }
      if (binding.codec === "json_string" && checked.raw !== undefined) {
        options.rawInputJson = checked.raw;
        options.stringBinding = true;
      }
      return options;
    }
    if (hooks.has("permission.request")) {
      yield ["permissionRequest", context.name, context.input, gateOptions("permission.request")];
      context.prepareInput = checked.prepare;
    }
    if (hooks.has("tool.before")) {
      const { decision, input } = yield [
        "beforeTool",
        context.name,
        context.input,
        gateOptions("tool.before"),
      ];
      context.prepareInput = () => {
        checked.prepare();
        if (Object.hasOwn(decision, "updated_input")) {
          context.args = replaceField(binding, context, input, "arg", decision.updated_input_json);
          if (!jsonEqual(input, toolInput(readField(binding, context))))
            throw new AwError("source_input_replace_mismatch");
          context.input = input;
        }
      };
    }
  }
}

function* after(context, result, stream) {
  const {
    hooks,
    target: { fields },
  } = context;
  const { sessionId, turnId } = context;
  let delivered = result;
  if (hooks.has("tool.after")) {
    if (!stream && context.strictAfter)
      result = delivered = isolateStrictValue(result);
    const projected = readField(fields.result, { ...context, result });
    if (context.withholdOnError && fields.result.optional && projected == null)
      throw new SourceResultWithheld("tool.after", {
        ...beforeOptions(context),
        toolName: context.name,
      });
    const decision = yield [
      "afterTool",
      context.name,
      context.input,
      projected,
      beforeOptions(context),
    ];
    if (Object.hasOwn(decision, "replaced_result")) {
      const options = {
        applyResult: (original, revision) =>
          replaceField(
            fields.result,
            { ...context, result: original },
            revision,
            "result",
          ),
      };
      delivered = stream
        ? applyStreamResult(result, decision.replaced_result, options)
        : applyToolResult(result, decision.replaced_result, options);
    }
  }
  if (hooks.has("turn.stop")) {
    const decision = yield ["turnStop", turnId, "completed", { sessionId }];
    if (decision.decision === "block")
      throw new SourceDenied("turn.stop", { sessionId, turnId });
  }
  if (hooks.has("session.end"))
    yield ["sessionEnd", "completed", { sessionId }];
  return delivered;
}

function runSync(steps, dispatch) {
  let step = steps.next();
  while (!step.done) step = steps.next(dispatch(step.value));
  return step.value;
}

async function runAsync(steps, dispatch) {
  let step = steps.next();
  while (!step.done) step = steps.next(await dispatch(step.value));
  return step.value;
}

function findSignal(receiver, args, target, resolver) {
  if (resolver) return resolver({ receiver, args, target });
  for (const arg of args) {
    if (types.isProxy(arg)) continue;
    if (arg instanceof AbortSignal) return arg;
    if (arg != null && typeof arg === "object") {
      const signal = Object.getOwnPropertyDescriptor(arg, "signal")?.value;
      if (!types.isProxy(signal) && signal instanceof AbortSignal)
        return signal;
    }
  }
}

function iteratorOf(value, async) {
  const acquire = async
    ? (value?.[Symbol.asyncIterator] ?? value?.[Symbol.iterator])
    : value?.[Symbol.iterator];
  const iterator = acquire ? acquire.call(value) : value;
  if (typeof iterator?.next !== "function")
    throw new AwError("source_callable_required");
  return iterator;
}

function iteratorStep(iterator, method, args) {
  if (typeof iterator[method] === "function")
    return Reflect.apply(iterator[method], iterator, args);
  if (method === "return") return { done: true, value: args[0] };
  throw args[0];
}

function profileIterator(async, run) {
  return {
    [async ? Symbol.asyncIterator : Symbol.iterator]() {
      return this;
    },
    next(...args) {
      return run("next", args);
    },
    return(...args) {
      return run("return", args);
    },
    throw(...args) {
      return run("throw", args);
    },
  };
}

// Retain call-time context, but admit async iterators only when first read.
export function lazyAsyncIterator(start) {
  let iterator;
  async function step(method, args) {
    const open = start;
    start = undefined;
    if (open && method === "next") iterator = iteratorOf(await open(), true);
    if (!iterator && method === "next") return { value: undefined, done: true };
    return iteratorStep(iterator ?? {}, method, args);
  }
  let pending;
  return profileIterator(true, (method, args) => {
    // The first read must enter admission before a same-turn teardown.
    const result = pending
      ? pending.then(() => step(method, args))
      : step(method, args);
    pending = result.catch(() => {});
    return result;
  });
}

function invokeStep(steps, dispatch, step) {
  let reply;
  try {
    reply = dispatch(step.value);
  } catch (error) {
    return steps.throw(error);
  }
  return steps.next(reply);
}

async function awaitStep(steps, dispatch, step) {
  let reply;
  try {
    reply = await dispatch(step.value);
  } catch (error) {
    return steps.throw(error);
  }
  return steps.next(reply);
}

function nativeStep(context, action, awaited = false) {
  if (!context.identity) return action();
  if (awaited)
    return runToolExecution(context.identity, () => nativeAwaitable(action()));
  // A sync target can return a Promise as an opaque value. Preserve its identity.
  let result;
  runToolExecution(context.identity, () => {
    result = action();
  });
  return result;
}

// Generators run in the reader's context. Mask the caller again on each step.
export function runProfileFallback(target, invoke) {
  if (!target.fields.tool_name || !currentExecutionContext()) return invoke();
  const run = (action) => runToolExecution({}, action);
  const async = target.call === "async_iter" || target.call === "async";
  const result = run(() => async ? nativeAwaitable(invoke()) : invoke());
  if (target.call !== "sync_iter" && target.call !== "async_iter") return result;
  function wrap(value) {
    const iterator = run(() => iteratorOf(value, async));
    return profileIterator(async, (method, args) =>
      run(() => {
        const step = iteratorStep(iterator, method, args);
        return async ? nativeAwaitable(step) : step;
      }),
    );
  }
  return async && types.isPromise(result) ? result.then(wrap) : wrap(result);
}

function instrumentStream(context, dispatch, open, release, async) {
  const { signal } = context;
  const { stream } = context.target;
  const maxStreamItems = stream?.max_items ?? DEFAULT_MAX_STREAM_ITEMS;
  const maxStreamBytes = stream?.max_bytes ?? DEFAULT_MAX_STREAM_BYTES;
  let collector;
  function openStream() {
    collector = streamCollector({
      observeAfter: context.hooks.has("tool.after"),
      strictAfter: context.strictAfter,
      bufferStream: stream?.buffer,
      maxStreamItems,
      maxStreamBytes,
    });
    return open();
  }
  const iterator = (value) => nativeStep(context, () => iteratorOf(value, async));
  const advance = (method, args) =>
    nativeStep(context, () => iteratorStep(native, method, args), async);
  let native = async ? undefined : iterator(openStream());
  let nativeDone = false;
  let closed = false;
  let delivery;
  let offset = 0;
  let completion;
  let pending = Promise.resolve();
  let cancellation;

  function close(cleanupError) {
    closed = true;
    cancellation?.[Symbol.dispose]();
    return release(cleanupError);
  }

  function* step(method, args) {
    if (
      closed ||
      (!native && method !== "next") ||
      (delivery && method !== "next")
    ) {
      yield () => close();
      if (method === "next") signal?.throwIfAborted();
      if (method === "throw") throw args[0];
      return { done: true, value: method === "return" ? args[0] : undefined };
    }
    try {
      if (method === "next") signal?.throwIfAborted();
      if (!delivery) {
        if (!native) {
          yield () => runAsync(before(context), dispatch);
          native = iterator(yield openStream);
        }
        let item = yield () => advance(method, args);
        nativeDone = item.done;
        if (signal?.aborted && method === "return" && !nativeDone)
          throw new AwError("source_cleanup_unconfirmed");
        while (!nativeDone) {
          signal?.throwIfAborted();
          collector.collect(item.value);
          if (!collector.buffered) return item;
          item = yield () => advance("next", []);
          nativeDone = item.done;
        }
        completion = item;
        if (
          method === "next" ||
          (collector.buffered && collector.items.length)
        ) {
          collector.finish();
          const delivered = yield () =>
            async
              ? runAsync(after(context, collector.items, true), dispatch)
              : runSync(after(context, collector.items, true), dispatch);
          signal?.throwIfAborted();
          if (collector.buffered) {
            if (
              delivered.length > maxStreamItems ||
              jsonEncodedBytes(delivered) > maxStreamBytes
            )
              throw new AwError("source_stream_result_too_large");
            delivery = delivered;
          }
        }
      }
      if (delivery && offset < delivery.length)
        return { done: false, value: delivery[offset++] };
      yield () => close();
      return completion;
    } catch (error) {
      let cleanupError;
      try {
        if (native && !nativeDone) {
          if (method === "return") throw error;
          const result = yield () => advance("return", []);
          if (!result.done) throw new AwError("source_cleanup_unconfirmed");
        }
      } catch (cause) {
        if (isAbortReason(cause, [signal])) throw cause;
        cleanupError = toolExecuted(
          new AwError("source_cleanup_unconfirmed", { cause }),
        );
        throw cleanupError;
      } finally {
        yield () => close(cleanupError);
      }
      throw native ? toolExecuted(error) : error;
    }
  }

  function run(method, args) {
    const steps = step(method, args);
    if (!async) {
      let item = steps.next();
      while (!item.done) item = invokeStep(steps, (action) => action(), item);
      return item.value;
    }
    const result = pending.then(async () => {
      let item = steps.next();
      while (!item.done)
        item = await awaitStep(steps, (action) => action(), item);
      return item.value;
    });
    pending = result.catch(() => {});
    return result;
  }

  cancellation =
    signal &&
    addAbortListener(signal, () => {
      try {
        const result = run("return", []);
        if (async) result.catch(() => {});
      } catch {
        /* The next read reports cancellation. */
      }
    });
  return profileIterator(async, run);
}

function sessionForCall(mapped, context, options, binding) {
  const local = readField(context.target.fields.session_id, context, mapped)
    ?? options.resolveSessionId?.(context);
  const store = local == null ? options.sessionStorage?.getStore() : undefined;
  return validateIdentity(
    local ?? (typeof store === "string" ? store : store?.sessionId) ?? binding.sessionId,
  );
}

export function runProfileCall({
  target,
  receiver,
  args,
  options,
  binding,
  callNative,
  release,
  entry,
}) {
  const context = { target, receiver, args };
  try {
    context.routes = binding.routes;
    context.signal = findSignal(receiver, args, target, options.resolveSignal);
    context.signal?.throwIfAborted();
    const { fields } = target;
    const mappedSession = entry ? entry.sessionId : fieldValue(fields.session_id, context);
    // A required session on a lazy iterator already binds the first Hook to its
    // entry value. A newly acquired Scope must reject drift before any Hook.
    if (entry) {
      const verifyEntry = () => {
        if (
          ((entry.cooperative || !options.requireSessionField) &&
            fieldValue(fields.session_id, context) !== mappedSession) ||
          fieldValue(fields.call_id, context) !== entry.callId ||
          fieldValue(fields.tool_name, context) !== entry.toolName
        ) throw new AwError("source_input_mutated");
      };
      verifyEntry();
      if (target.call === "async_iter") context.verifyEntry = verifyEntry;
    }
    context.sessionId = options.requireSessionField
      ? validateIdentity(mappedSession)
      : sessionForCall(mappedSession, context, options, binding);
    context.turnId = validateIdentity(
      readField(target.fields.turn_id, context) ?? randomUUID(),
    );
    context.hooks = new Set(
      binding.routes.hooks
        .map(({ event }) => event)
        .filter((event) => target.hooks[event]),
    );
    function verifyIdentity() {
      if (
        ((options.requireSessionField || context.name !== undefined) &&
          fieldValue(fields.session_id, context) !== mappedSession) ||
        (context.name !== undefined &&
          (readField(target.fields.tool_name, context) !== context.name ||
           readField(target.fields.call_id, context) !== context.mappedCallId))
      )
        throw new AwError("source_input_mutated");
    }
    let dispatched = false;
    const dispatch = (operation, sync) => {
      context.signal?.throwIfAborted();
      if (dispatched && (operation[0] === "permissionRequest" || operation[0] === "beforeTool"))
        verifyIdentity();
      dispatched = true;
      return binding.dispatch(operation, {
        signal: context.signal,
        sync,
      });
    };
    const syncDispatch = (operation) => dispatch(operation, true);
    const open = () => {
      context.signal?.throwIfAborted();
      context.prepareInput?.();
      context.preparePrompt?.();
      verifyIdentity();
      if (context.name !== undefined) {
        context.identity = {
          taskId: binding.scope?.taskId,
          toolName: context.name,
          ...beforeOptions(context),
        };
      }
      const invoke = () => callNative(context.args);
      if (options.threadCarrier && target.call === "sync" && context.identity && !binding.scope?.fallback)
        return nativeStep(context, () => runMarkedTool(context, binding, options, invoke));
      return nativeStep(context, invoke, target.call === "async" || target.call === "async_iter");
    };
    if (target.call === "async_iter") {
      return instrumentStream(context, dispatch, open, release, true);
    }
    if (target.call === "async") {
      return (async () => {
        try {
          await runAsync(before(context), dispatch);
          const result = await open();
          try {
            context.signal?.throwIfAborted();
            return await runAsync(after(context, result, false), dispatch);
          } catch (error) {
            throw toolExecuted(error);
          }
        } finally {
          await release();
        }
      })();
    }
    runSync(before(context), syncDispatch);
    if (target.call === "sync_iter")
      return instrumentStream(context, syncDispatch, open, release, false);
    const result = open();
    try {
      context.signal?.throwIfAborted();
      return runSync(after(context, result, false), syncDispatch);
    } catch (error) {
      throw toolExecuted(error);
    } finally {
      release();
    }
  } catch (error) {
    if (target.call === "async") return Promise.reject(error).finally(release);
    if (context.pendingCleanup) {
      // Restore the shared binding before waiting. The call ledger tracks this promise.
      const previous = binding.release;
      binding.release = async () => {
        if (previous) binding.release = previous;
        else delete binding.release;
        try {
          const step = await context.pendingCleanup;
          if (step?.done === false) throw new AwError("source_cleanup_unconfirmed");
        } catch (cause) {
          try { await previous?.(); } catch { /* Keep the first failure. */ }
          throw cause || new AwError("source_cleanup_unconfirmed", { cause });
        }
        await previous?.();
      };
    }
    release(context.cleanupError);
    throw error;
  }
}
