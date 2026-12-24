/** Framework-free language-level Hook Source runtime over aw-hook-source/v1. */
import { createHash, randomUUID } from "node:crypto";
import { Admission } from "./admission.mjs";
import { Instance } from "./client.mjs";
import {
  defaultExtractText,
  findPrototypeDescriptor,
  isAsyncGeneratorFunction,
  readStream,
  snapshotInputArg,
  toolExecuted,
  normalizeJson,
  restoreEntries,
  snapshotToolInput,
  validateIdentity,
} from "./source-helpers.mjs";
import {
  DEFAULT_MAX_STREAM_BYTES,
  SourceResultWithheld,
  buildToolWrapper,
} from "./source-mutation.mjs";
import { AwError } from "./transport.mjs";

import { SOURCE_PROTOCOL, sourceCapabilities, confirmSourceRoutes, toolSources, toolRoutes, skippedToolDecision } from "./source-profile.mjs";
export { SOURCE_PROTOCOL, DEFAULT_SOURCE_EVENTS, sourceCapabilities, confirmSourceRoutes } from "./source-profile.mjs";
export { currentExecutionContext } from "./execution-context.mjs";
export { DEFAULT_MAX_STREAM_BYTES, SourceResultWithheld };

export const DEFAULT_MAX_STREAM_ITEMS = 1024;
const WRAPPED = Symbol("aw.source.wrapped");

export class SourceDenied extends AwError {
  constructor(event, { sessionId, callId, turnId, toolName, toolExecuted } = {}) {
    super("source_denied", { transport: false });
    this.name = "SourceDenied";
    this.event = event;
    this.sessionId = sessionId;
    this.callId = callId;
    this.turnId = turnId;
    this.toolName = toolName;
    if (typeof toolExecuted === "boolean") this.toolExecuted = toolExecuted;
  }
}

export class SourceSession {
  constructor(
    source,
    { sessionId, events, timeoutMs = 5000, cwd, environment } = {},
  ) {
    this._source = source;
    this.sessionId = validateIdentity(sessionId ?? randomUUID());
    const declared = Object.keys(source.instance.options.capabilities.events);
    const selected = events === undefined ? declared : [...new Set(events)];
    if (
      !Array.isArray(selected) ||
      !selected.length ||
      selected.some((event) => !declared.includes(event))
    )
      throw new AwError("admission_event_unavailable");
    this.events = Object.freeze(selected);
    this.admission = new Admission(source.instance, {
      events: [...this.events],
      timeoutMs,
      cwd,
      environment,
    });
    this.closed = false;
    this._instrumentations = [];
    this._activeStreams = new Set();
    this._activeCalls = new Set();
    this._taskClosed = false;
    this._shutdown = new AbortController();
    if (source._closed) throw new AwError("source_closed");
    source._sessions.add(this);
  }

  get task() {
    return this.admission.task;
  }

  get fallback() {
    return this.admission.fallback;
  }

  get signal() {
    return this._shutdown.signal;
  }

  get toolOwners() {
    return this.task?.toolOwners;
  }

  _observeAfter(name) {
    return !this.fallback && Boolean(this._tools?.after(name));
  }

  _strictAfter(name) {
    return !this.fallback && Boolean(this._tools?.strict(name));
  }

  _requireOpen() {
    if (this.closed) throw new AwError("source_session_closed");
  }

  async _runAdmittedCall(fn) {
    this._requireOpen();
    const { promise, resolve } = Promise.withResolvers();
    this._activeCalls.add(promise);
    try {
      return await fn();
    } finally {
      this._activeCalls.delete(promise);
      resolve();
    }
  }

  _combineSignal(signal) {
    if (!signal || signal === this.signal) return this.signal;
    return AbortSignal.any([signal, this.signal]);
  }

  async prepare(signal) {
    this._requireOpen();
    signal?.throwIfAborted();
    await this.admission.prepare(this._combineSignal(signal));
    if (!this.fallback && this.task) {
      if (!this.task._activeScope()) throw this.task.connectionError ?? new AwError("task_closed");
      const { hooks } = this.task.routes;
      if (this._tools?.hooks !== hooks || this._tools.count !== hooks.length)
        this._tools = toolRoutes(this._source.instance.options.capabilities, this.task.routes, this.events);
    }
    this._requireOpen();
    signal?.throwIfAborted();
  }

  async _lifecycle(event, fields, { sessionId = this.sessionId, sessionEpoch, signal }) {
    validateIdentity(sessionId);
    if (sessionEpoch !== undefined) fields.session_epoch = validateIdentity(sessionEpoch);
    if (!this.events.includes(event))
      throw new AwError("semantic_event_unavailable");
    const combined = this._combineSignal(signal);
    await this.prepare(combined);
    return this._runAdmittedCall(async () => {
      const decision = await this.task.emit(
        event,
        { session_id: sessionId, ...fields },
        combined,
      );
      if (decision.decision === "block") return decision;
      this._requireOpen();
      signal?.throwIfAborted();
      return decision;
    });
  }

  async compactBefore(trigger, { id = randomUUID(), context, contextRevision, sessionId, turnId, signal } = {}) {
    if (!["manual", "automatic", "unknown"].includes(trigger))
      throw new AwError("invalid_compaction_trigger");
    const compaction = { id: validateIdentity(id), trigger };
    if (contextRevision !== undefined) compaction.context_revision = validateIdentity(contextRevision);
    const fields = { compaction };
    if (context !== undefined) fields.compaction_context = context;
    if (turnId !== undefined) fields.turn_id = validateIdentity(turnId);
    await this._lifecycle("compact.before", fields, { sessionId, signal });
  }

  async sessionStart(options = {}) {
    return this._lifecycle("session.start", {}, options);
  }

  async beforeModelRequest({ requestId, attempt, model, api, body, turnId, sessionId, signal }) {
    // Strings are immutable across the await. The sender must reuse the same UTF-8 body.
    if (typeof body !== "string" || !Number.isSafeInteger(attempt) || attempt < 1 ||
        !["responses", "chat-completions", "anthropic-messages"].includes(api))
      throw new AwError("invalid_model_request");
    const fields = {
      model_request: {
        request_id: validateIdentity(requestId),
        attempt,
        model: validateIdentity(model),
        api,
        body_sha256: createHash("sha256").update(body).digest("hex"),
      },
    };
    if (turnId !== undefined) fields.turn_id = validateIdentity(turnId);
    return this._lifecycle("model.before_request", fields, { sessionId, signal });
  }

  async turnStop(turnId, reason, { attemptId, sessionId, signal } = {}) {
    const fields = { turn_id: validateIdentity(turnId), reason: validateIdentity(reason) };
    if (attemptId !== undefined) fields.attempt_id = validateIdentity(attemptId);
    return this._lifecycle("turn.stop", fields, { sessionId, signal });
  }

  async sessionEnd(reason, options = {}) {
    return this._lifecycle("session.end", { reason: validateIdentity(reason) }, options);
  }

  async submit(text, { turnId, sessionId = this.sessionId, signal } = {}) {
    validateIdentity(sessionId);
    this._requireOpen();
    signal?.throwIfAborted();
    if (!this.events.includes("input.submit"))
      throw new AwError("semantic_event_unavailable");
    if (typeof text !== "string")
      throw new AwError("source_input_text_required");
    const resolvedTurn = validateIdentity(turnId ?? randomUUID());
    const combined = this._combineSignal(signal);
    await this.prepare(combined);
    return this._runAdmittedCall(async () => {
      const decision = await this.task.emit(
        "input.submit",
        { session_id: sessionId, turn_id: resolvedTurn, text },
        combined,
      );
      if (decision.decision === "block")
        throw new SourceDenied("input.submit", {
          sessionId,
          turnId: resolvedTurn,
        });
      this._requireOpen();
      signal?.throwIfAborted();
      return decision;
    });
  }

  async beforeTool(name, input, options = {}) {
    return this._toolGate("tool.before", name, input, options);
  }

  async permissionRequest(name, input, options = {}) {
    return this._toolGate("permission.request", name, input, options);
  }

  async _toolGate(event, name, input, { callId, sessionId = this.sessionId, signal, toolSource, rawInputJson, verifyNative, stringBinding = false } = {}) {
    validateIdentity(sessionId);
    this._requireOpen();
    signal?.throwIfAborted();
    const toolName = validateIdentity(name);
    const resolvedCall = validateIdentity(callId ?? randomUUID());
    const combined = this._combineSignal(signal);
    const skipBefore = () => event === "tool.before" && this._tools && !this._tools.before(toolName);
    let snapshot, failure;
    if (!skipBefore() || this._observeAfter(toolName)) {
      try {
        snapshot = snapshotToolInput(input);
      } catch (error) {
        failure = { error };
      }
    }
    await this.prepare(combined);
    const skipped = skipBefore();
    if (skipped && !this._observeAfter(toolName)) snapshot = input;
    else if (failure) throw failure.error;
    if (skipped)
      return {
        callId: resolvedCall,
        input: snapshot,
        decision: skippedToolDecision(this, event, toolSource),
      };
    if (this.events.includes(event)) {
      return this._runAdmittedCall(async () => {
        const decision = await this.task.emit(
          event,
          {
            session_id: sessionId,
            call_id: resolvedCall,
            name: toolName,
            input: snapshot,
            ...(toolSource !== undefined && { aw_tool_source: toolSource }),
            ...(rawInputJson === undefined ? {} : { raw_input_json: rawInputJson }),
          },
          combined,
          verifyNative,
          stringBinding,
        );
        if (decision.decision === "block")
          throw new SourceDenied(event, {
            sessionId,
            callId: resolvedCall,
            toolName,
          });
        this._requireOpen();
        signal?.throwIfAborted();
        let effective = snapshot;
        let outDecision = decision;
        if (Object.hasOwn(decision, "updated_input")) {
          effective = snapshotToolInput(decision.updated_input);
          outDecision = { ...decision, updated_input: effective };
        }
        return { callId: resolvedCall, input: effective, decision: outDecision };
      });
    }
    this._requireOpen();
    signal?.throwIfAborted();
    if (event === "permission.request") throw new AwError("approval_unavailable");
    return {
      callId: resolvedCall,
      input: snapshot,
      decision: { decision: "continue", coverage: "not_configured" },
    };
  }

  async afterTool(name, input, result, { callId, sessionId = this.sessionId, signal, toolSource } = {}) {
    try {
      this._requireOpen();
      validateIdentity(sessionId);
      if (!this.events.includes("tool.after"))
        return { decision: "continue", coverage: "not_configured" };
      await this.prepare(signal);
      return await this._runAdmittedCall(() =>
        this._afterAdmittedTool(name, input, result, { callId, sessionId, signal, toolSource }),
      );
    } catch (error) {
      throw toolExecuted(error);
    }
  }

  async _afterAdmittedTool(
    name,
    input,
    result,
    { callId, sessionId = this.sessionId, signal, normalized = false, toolSource },
  ) {
    try {
      if (this._taskClosed) throw new AwError("source_session_closed");
      if (!this._observeAfter(name))
        return skippedToolDecision(this, "tool.after", toolSource);
      const toolName = validateIdentity(name);
      const resolvedCall = validateIdentity(callId);
      const snapshot = snapshotToolInput(input);
      const decision = await this.task.emit(
        "tool.after",
        {
          session_id: sessionId,
          call_id: resolvedCall,
          name: toolName,
          input: snapshot,
          ...(toolSource !== undefined && { aw_tool_source: toolSource }),
          result: normalized ? result : normalizeJson(result),
        },
        signal,
      );
      if (decision.decision === "withhold")
        throw new SourceResultWithheld("tool.after", {
          sessionId,
          callId: resolvedCall,
          toolName,
        });
      if (decision.decision === "block")
        throw new SourceDenied("tool.after", {
          sessionId,
          callId: resolvedCall,
          toolName,
        });
      return decision;
    } catch (error) {
      throw toolExecuted(error);
    }
  }

  wrapInputStream(fn, options = {}) {
    return this.wrapInput(fn, { ...options, stream: true });
  }

  wrapInput(
    fn,
    {
      extractText,
      extractTurnId,
      extractSignal,
      snapshotArg,
      stream: asStream,
    } = {},
  ) {
    if (typeof fn !== "function") throw new AwError("source_callable_required");
    const session = this;
    const textOf = extractText ?? defaultExtractText;
    const streaming = asStream === true || isAsyncGeneratorFunction(fn);
    async function dispatch(receiver, args, signal) {
      const callArgs = args.map((arg) => snapshotInputArg(arg, snapshotArg));
      const text = textOf(...callArgs);
      const turnId = extractTurnId?.(...callArgs);
      await session.submit(text, { turnId, signal });
      session._requireOpen();
      signal?.throwIfAborted();
      if (textOf(...callArgs) !== text)
        throw new AwError("source_input_mutated");
      const invoke = () => fn.apply(receiver, callArgs);
      return streaming ? invoke() : session._runAdmittedCall(invoke);
    }
    if (streaming) {
      async function* wrappedStream(...args) {
        const signal = extractSignal?.(...args);
        yield* readStream(
          (stop) => dispatch(this, args, stop),
          session.signal,
          signal,
          session._activeStreams,
        );
      }
      wrappedStream[WRAPPED] = true;
      return wrappedStream;
    }
    async function wrapped(...args) {
      return dispatch(this, args, extractSignal?.(...args));
    }
    wrapped[WRAPPED] = true;
    return wrapped;
  }

  wrapToolStream(fn, options = {}) {
    return this.wrapTool(fn, { ...options, stream: true });
  }

  wrapTool(fn, options = {}) {
    // Reject mixed ownership before an after-only policy can let an untracked tool run.
    if (this._source.instance.options.toolSources)
      throw new AwError("sdk_tool_sources_unsupported");
    return buildToolWrapper(
      this,
      fn,
      { maxStreamItems: DEFAULT_MAX_STREAM_ITEMS, ...options },
      WRAPPED,
    );
  }

  instrument(target, { inputMethods = [], toolMethods = [] } = {}) {
    this._requireOpen();
    if (!target || (typeof target !== "object" && typeof target !== "function"))
      throw new AwError("source_target_required");
    const inputSpec = Array.isArray(inputMethods)
      ? Object.fromEntries(inputMethods.map((name) => [name, {}]))
      : { ...inputMethods };
    const toolSpec = Array.isArray(toolMethods)
      ? Object.fromEntries(toolMethods.map((name) => [name, {}]))
      : Object.fromEntries(
          Object.entries(toolMethods).map(([attr, spec]) => [
            attr,
            typeof spec === "string" ? { name: spec } : { ...spec },
          ]),
        );
    if (Object.keys(toolSpec).length && this._source.instance.options.toolSources)
      throw new AwError("sdk_tool_sources_unsupported");
    for (const name of Object.keys(inputSpec)) {
      if (Object.hasOwn(toolSpec, name))
        throw new AwError("source_method_conflict");
    }
    const entries = [];
    try {
      for (const [name, opts] of Object.entries(inputSpec))
        entries.push(this._patchOne(target, name, this.wrapInput, opts));
      for (const [name, opts] of Object.entries(toolSpec))
        entries.push(
          this._patchOne(target, name, this.wrapTool, { name, ...opts }),
        );
    } catch (error) {
      try {
        restoreEntries(entries);
      } catch {}
      throw error;
    }
    let restored = false;
    const handle = {
      get restored() {
        return restored;
      },
      restore() {
        if (restored) return;
        restored = true;
        restoreEntries(entries);
      },
    };
    if (typeof Symbol.dispose === "symbol")
      handle[Symbol.dispose] = () => handle.restore();
    this._instrumentations.push(handle);
    return handle;
  }

  _patchOne(target, name, factory, opts) {
    if (!(name in target)) throw new AwError("source_attribute_missing");
    const hadOwn = Object.hasOwn(target, name);
    const descriptor = hadOwn
      ? Object.getOwnPropertyDescriptor(target, name)
      : findPrototypeDescriptor(target, name);
    if (!descriptor || descriptor.get || descriptor.set)
      throw new AwError("source_not_patchable");
    if (hadOwn && (!descriptor.writable || !descriptor.configurable))
      throw new AwError("source_not_patchable");
    if (!hadOwn && !Object.isExtensible(target))
      throw new AwError("source_not_patchable");
    const original = descriptor.value;
    if (typeof original !== "function")
      throw new AwError("source_callable_required");
    if (original[WRAPPED]) throw new AwError("source_already_instrumented");
    const wrapper = factory.call(this, original, opts);
    try {
      Object.defineProperty(target, name, {
        value: wrapper,
        writable: true,
        configurable: true,
        enumerable: hadOwn ? Boolean(descriptor.enumerable) : false,
      });
    } catch (error) {
      throw new AwError("source_not_patchable", { cause: error });
    }
    if (target[name] !== wrapper) throw new AwError("source_not_patchable");
    return { target, name, hadOwn, descriptor, wrapper };
  }

  async close(options = {}) {
    if (options === null || typeof options !== "object")
      throw new AwError("invalid_attach_timeout");
    const { timeoutMs = this.admission.options.timeoutMs } = options;
    if (!Number.isInteger(timeoutMs) || timeoutMs < 100 || timeoutMs > 60000)
      throw new AwError("invalid_attach_timeout");
    this.closed = true;
    this._shutdown.abort(new AwError("source_session_closed"));
    this._closing ??= this._drain();
    let timer;
    try {
      await Promise.race([
        this._closing,
        new Promise((_, reject) => {
          timer = setTimeout(
            () => reject(new AwError("source_close_pending")),
            timeoutMs,
          );
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  }

  async _drain() {
    const errors = [];
    while (this._activeStreams.size || this._activeCalls.size) {
      const streams = [...this._activeStreams];
      this._activeStreams.clear();
      const results = await Promise.allSettled(streams.map((close) => close()));
      for (const stream of results)
        if (stream.status === "rejected") errors.push(stream.reason);
      if (this._activeCalls.size) await Promise.all([...this._activeCalls]);
    }
    const handles = this._instrumentations.splice(0).reverse();
    for (const handle of handles) {
      try {
        handle.restore();
      } catch (error) {
        errors.push(error);
      }
    }
    this._taskClosed = true;
    try {
      await this.admission.close();
    } catch (error) {
      errors.push(error);
    }
    this._source._sessions.delete(this);
    if (errors.length) {
      if (this._source._closed) this._source._drainErrors ??= errors;
      throw errors[0];
    }
  }
}

export class LanguageSource {
  constructor(instance, { ownsInstance = false } = {}) {
    const caps = instance?.options?.capabilities;
    if (caps?.adapter !== "sdk" || caps?.version !== SOURCE_PROTOCOL)
      throw new AwError("semantic_profile_required");
    this.instance = instance;
    this._ownsInstance = ownsInstance;
    this._sessions = new Set();
    this._closed = false;
  }

  static create({
    endpoint,
    target,
    availability = "required",
    onApprovalRequested,
    reloadable = false,
    nativeToolHooks,
    events,
    replaceInput = false,
    replaceResult = false,
    withholdResult = false,
    cwd,
    environment,
    config,
    timeoutMs,
    reconnectMs,
  }) {
    if (nativeToolHooks !== undefined && (reloadable || availability !== "required"))
      throw new AwError("sdk_tool_sources_unsupported");
    const capabilities = sourceCapabilities(events, {
      onApprovalRequested,
      replaceInput,
      replaceResult,
      withholdResult,
    });
    // Instance infers approval events when a presenter has no declared ask.
    if (
      typeof onApprovalRequested === "function" &&
      !Object.values(capabilities.events).some((effects) => effects.includes("ask"))
    )
      onApprovalRequested = undefined;
    const instance = new Instance({
      ...(nativeToolHooks !== undefined && { toolSources: toolSources(capabilities, nativeToolHooks) }),
      reloadable,
      onApprovalRequested,
      endpoint,
      target,
      capabilities,
      availability,
      ...(cwd !== undefined ? { cwd } : {}),
      ...(environment !== undefined ? { environment } : {}),
      ...(config !== undefined ? { config } : {}),
      ...(timeoutMs !== undefined ? { timeoutMs } : { prepareTimeoutMs: 5000 }),
      ...(reconnectMs !== undefined ? { reconnectMs } : {}),
      install: (routes) => confirmSourceRoutes(capabilities, routes),
    });
    return new LanguageSource(instance, { ownsInstance: true });
  }

  connect() {
    return this.instance.connect();
  }

  start() {
    this.instance.start();
  }

  listen(options) {
    this.instance.listen(options);
  }

  stop() {
    return this.instance.stop();
  }

  session(options) {
    return new SourceSession(this, options);
  }

  async withSession(options, callback) {
    const session = this.session(options);
    try {
      if (this.instance.options.reloadable || this.instance.options.toolSources)
        await session.prepare();
      return await callback(session);
    } finally {
      await session.close();
    }
  }

  async close(options = {}) {
    if (options === null || typeof options !== "object")
      throw new AwError("invalid_attach_timeout");
    const { closeInstance = this._ownsInstance, timeoutMs } = options;
    if (
      timeoutMs !== undefined &&
      (!Number.isInteger(timeoutMs) || timeoutMs < 100 || timeoutMs > 60000)
    )
      throw new AwError("invalid_attach_timeout");
    this._closed = true;
    const errors = [];
    const results = await Promise.allSettled(
      [...this._sessions].map((active) =>
        active.close(timeoutMs === undefined ? undefined : { timeoutMs }),
      ),
    );
    for (const result of results)
      if (result.status === "rejected") errors.push(result.reason);
    const isPending = (error) =>
      error instanceof AwError && error.code === "source_close_pending";
    if (this._sessions.size) {
      const pending = errors.find(isPending);
      if (pending) throw pending;
    } else {
      const remaining = errors.filter((error) => !isPending(error));
      if (closeInstance) {
        try {
          await this.instance.close();
        } catch (error) {
          remaining.push(error);
        }
      }
      errors.length = 0;
      errors.push(...remaining);
    }
    if (errors.length) throw errors[0];
    if (this._drainErrors) throw this._drainErrors[0];
  }
}
