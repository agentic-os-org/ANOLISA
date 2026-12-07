/** Application-owned instances and immutable per-task availability. */
import { setTimeout as approvalDelay } from "node:timers/promises";
import { encodeApprovalInput, parseApprovalInput, presentApprovals } from "./approval.mjs";
export { checkNativeApprovalInput, presentApprovals, toAcpPermissionRequest, resolveAcpPermissionResponse, SingleUseAcpOptions } from "./approval.mjs";
import { readFile, realpath } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import { checkedReplacement, cloneStrictPlainJson, jsonEqual, matchesTool, parseSdkDirective, UNCLONEABLE, withSignal } from "./source-helpers.mjs";
import { AwError, rpc, SDK, sameIdentity } from "./transport.mjs";
export { AwError } from "./transport.mjs";
export { Admission, degradesAttachment } from "./admission.mjs";
import { Controller } from "./control.mjs";
const neutral = () => ({
  code: 0,
  stdout: Buffer.alloc(0),
  stderr: Buffer.alloc(0),
});
const UNSET = Symbol("unset");

export class Instance {
  constructor(options) {
    if (!["required", "native_fallback"].includes(options.availability))
      throw new AwError("availability_required");
    if (typeof options.install !== "function")
      throw new AwError("ready_confirmation_required");
    const capabilities = structuredClone(options.capabilities);
    if (options.onApprovalRequested !== undefined && typeof options.onApprovalRequested !== "function")
      throw new AwError("approval_presenter_required");
    const infer = options.onApprovalRequested && capabilities.adapter === "sdk" &&
      !Object.values(capabilities.events).some(effects => effects.includes("ask"));
    if (infer) capabilities.events["permission.request"] ??= ["observe", "block"];
    for (const [event, effects] of Object.entries(capabilities?.events ?? {})) {
      if (infer &&
          ["tool.before", "permission.request"].includes(event) && !effects.includes("ask")) effects.push("ask");
      if (effects.includes("ask") && !options.onApprovalRequested) throw new AwError("approval_presenter_required");
    }
    this.options = Object.freeze({
      timeoutMs: 1000,
      reconnectMs: 1000,
      ...options,
      capabilities,
      environment: options.environment && { ...options.environment },
    });
    if (
      !Number.isInteger(this.options.reconnectMs) ||
      this.options.reconnectMs < 100 ||
      this.options.reconnectMs > 60000
    )
      throw new AwError("invalid_reconnect_interval");
    this.state = "detached";
    this.tasks = new Set();
    this.closed = false;
  }
  async connect() {
    if (this.closed) throw new AwError("instance_closed");
    if (this.state === "ready") return true;
    if (this.connecting) return this.connecting;
    this.connecting = this.prepare().finally(() => {
      this.connecting = undefined;
    });
    return this.connecting;
  }
  async prepare() {
    const o = this.options;
    try {
      const discovery = await rpc(
        o.endpoint,
        null,
        { method: "status" },
        o.timeoutMs,
      );
      if (discovery.result.sdk_protocol !== SDK)
        throw new AwError("sdk_protocol_version");
      const identity = discovery.identity;
      if (this.retired && sameIdentity(this.retired.identity, identity))
        await this.releaseRegistration(this.retired);
      this.retired = undefined;
      this.cwd = await realpath(o.cwd ?? process.cwd());
      this.environment = { ...(o.environment ?? process.env) };
      const stat = await readFile("/proc/self/stat", "utf8");
      const ticks = stat
        .slice(stat.lastIndexOf(")") + 1)
        .trim()
        .split(/\s+/)[19];
      const owner = { pid: process.pid, start_ticks: ticks };
      const recovered =
        this.pending && sameIdentity(this.pending.identity, identity);
      if (!recovered)
        this.pending = { identity, key: { request_id: randomUUID(), owner } };
      const { key } = this.pending;
      const command = recovered
        ? { action: "query", key }
        : {
            action: "register_sdk",
            sdk_version: SDK,
            availability: o.availability,
            key,
            target: o.target,
            capabilities: o.capabilities,
            cwd: this.cwd,
            environment: this.environment,
            ...(o.config === undefined ? {} : { config: o.config }),
          };
      const call = async (operation) =>
        (await rpc(o.endpoint, identity, operation, o.timeoutMs)).result;
      let result;
      try {
        result = await call({ method: "registration", command });
      } catch (error) {
        if (recovered && error.code === "registration_unknown") {
          this.pending = undefined;
          return false;
        }
        throw error;
      }
      if (result.state === "preparing") return false;
      if (["released", "expired"].includes(result.state)) {
        this.pending = undefined;
        return false;
      }
      if (result.state === "failed")
        throw new AwError(result.error ?? "registration_failed");
      if (!["pending_ready", "ready"].includes(result.state))
        throw new AwError("registration_unavailable");
      this.pending.handle = result.handle;
      if ((await o.install(result.routes)) !== true)
        throw new AwError("ready_not_confirmed");
      if (this.closed) throw new AwError("instance_closed");
      const ready = await call({
        method: "registration",
        command: {
          action: "ready",
          handle: result.handle,
          policy_revision: result.policy_revision,
        },
      });
      if (ready.state !== "ready") throw new AwError("ready_not_confirmed");
      const connection = {
        identity,
        handle: result.handle,
        routes: result.routes,
      };
      if (this.confirmControl) {
        this.confirming = true;
        try {
          await this.confirmControl(connection);
        } finally {
          this.confirming = false;
        }
      }
      this.connection = connection;
      this.startPresenter();
      this.pending = undefined;
      this.state = "ready";
      this.attachmentUnavailable = false;
      this.lastError = undefined;
      return true;
    } catch (error) {
      this.lastError = error;
      this.state = "unavailable";
      if (o.availability === "native_fallback" && error.unavailable)
        return false;
      throw error;
    }
  }
  listen({ automatic = false } = {}) {
    if (this.closed) throw new AwError("instance_closed");
    if (this.controller && !this.controller.finished)
      throw new AwError("sdk_control_already_listening");
    if (this.connecting) throw new AwError("sdk_control_busy");
    clearInterval(this.timer);
    this.timer = undefined;
    this.controller = new Controller(this, automatic);
  }
  async detachControl() {
    if ([...this.tasks].some((task) => !task.closed && !task.fallback))
      throw new AwError("sdk_control_busy");
    this.detaching = true;
    try {
      await Promise.all([...this.tasks].map((task) => task.close()));
      const connection =
        this.connection ??
        this.retired ??
        (this.pending?.handle ? this.pending : undefined);
      if (connection) {
        if (
          !this.controller?.identity ||
          sameIdentity(connection.identity, this.controller.identity)
        )
          await this.releaseRegistration(connection);
      }
      this.presenter?.abort();
      this.connection = this.retired = this.pending = undefined;
      this.state = "detached";
      this.lastError = undefined;
    } finally {
      this.detaching = false;
    }
  }
  startPresenter() {
    const callback = this.options.onApprovalRequested;
    if (!callback || !this.connection || this.presenter && !this.presenter.signal.aborted) return;
    const connection = this.connection;
    const { identity, handle } = connection;
    const controller = this.presenter = new AbortController();
    this.pump = presentApprovals(this.options.endpoint, identity, handle.binding.instance_id,
      callback, controller.signal).catch(error => {
        if (!controller.signal.aborted && this.connection === connection) {
          this.lastError = error;
          this.lost(connection, error);
        }
        controller.abort();
      });
  }
  start() {
    if (this.controller && !this.controller.finished)
      throw new AwError("sdk_control_already_listening");
    if (this.closed) throw new AwError("instance_closed");
    this.startPresenter();
    if (this.timer) return;
    const attempt = () => {
      this.connect().catch((error) => {
        this.lastError = error;
        if (!error.unavailable) this.stop();
      });
    };
    attempt();
    this.timer = setInterval(attempt, this.options.reconnectMs);
    this.timer.unref();
  }
  async stop() {
    this.presenter?.abort();
    clearInterval(this.timer);
    this.timer = undefined;
    await this.pump;
    return (
      this.controller?.stop().catch((error) => {
        this.lastError = error;
      }) ?? Promise.resolve()
    );
  }
  lost(connection, error = new AwError("ECONNRESET", { transport: true })) {
    if (this.connection === connection) {
      this.presenter?.abort();
      this.state = "unavailable";
      this.attachmentUnavailable = true;
      this.retired = connection;
      this.connection = undefined;
    }
    for (const task of this.tasks)
      if (task.connection === connection) {
        task.connectionError = error;
        task.fallback = this.options.availability === "native_fallback";
      }
  }
  async task({
    signal,
    cwd,
    environment,
    deferAcknowledgement = false,
  } = {}) {
    signal?.throwIfAborted();
    // The CLI may already have observed the acknowledgement. Join only this
    // final handshake so a new Task cannot permanently snapshot native fallback.
    if (this.confirming) {
      await (signal ? withSignal(this.connecting, signal) : this.connecting);
      signal?.throwIfAborted();
    }
    if (this.detaching) throw new AwError("sdk_control_busy");
    if (this.closed) throw new AwError("instance_closed");
    if (this.state !== "ready" && this.options.availability === "required")
      throw new AwError("instance_not_ready");
    if (this.lastError && !this.lastError.unavailable) throw this.lastError;
    const task = new Task(this, this.connection, signal, cwd, environment);
    this.tasks.add(task);
    try {
      await task.open(deferAcknowledgement);
      // close() may have drained this Task after the Service acknowledged it.
      if (this.closed || task.closed) throw new AwError(this.closed ? "instance_closed" : "task_closed");
      return task;
    } catch (error) {
      try {
        await task.close();
      } catch {}
      throw error;
    }
  }
  /** Report attachment shutdown faults without replacing the native outcome. */
  async closeAttached() {
    try { await this.close(); }
    catch { process.stderr.write("AW attached instance release failed\n"); }
  }
  close() {
    this.closed = true;
    // Concurrent callers share one shutdown; a failed one can be retried.
    this.closing ??= this.shutdown().finally(() => { this.closing = undefined; });
    return this.closing;
  }
  /** Run every cleanup stage, then report the earliest unresolved failure. */
  async shutdown() {
    let stopped;
    try {
      await this.stop();
      await this.controller?.stop();
    } catch (error) {
      stopped = error;
    }
    if (this.connecting) await this.connecting.catch(() => {});
    const tasks = [...this.tasks];
    const releases = await Promise.allSettled(tasks.map((task) => task.close()));
    const connection =
      this.connection ??
      this.retired ??
      (this.pending?.handle ? this.pending : undefined);
    this.state = "closed";
    let released;
    if (connection) {
      try {
        await this.releaseRegistration(connection);
      } catch (error) {
        released = error;
      }
    }
    // A confirmed root release drains children bound to the same registration.
    const children = releases.flatMap((result, index) =>
      result.status === "rejected" && !(connection?.released && tasks[index].connection === connection)
        ? [result.reason] : []);
    if (!released) this.connection = this.retired = this.pending = undefined;
    else if (released.unavailable && !stopped && !children.length) {
      // Offline shutdown is best effort. Retain the handle for a later close.
      process.stderr.write("AW registration release pending\n");
      return;
    }
    throwCleanup([stopped, ...children, released]);
  }
  async releaseRegistration(connection) {
    const { result } = await rpc(
      this.options.endpoint,
      connection.identity,
      {
        method: "registration",
        command: { action: "release", handle: connection.handle },
      },
      this.options.timeoutMs,
    );
    if (result?.state !== "released" || !isDeepStrictEqual(result.handle, connection.handle))
      throw new AwError("release_not_confirmed");
    connection.released = true;
  }
}

/** Cancellation first, then stage order; later failures are reported by category only. */
function throwCleanup(failures) {
  const errors = failures.filter(Boolean);
  if (!errors.length) return;
  const first = errors.find((error) => error?.name === "AbortError") ?? errors[0];
  for (const error of errors)
    if (error !== first)
      process.stderr.write(`AW cleanup error suppressed; cause=${
        /^[A-Za-z0-9_.:-]{1,128}$/.test(error?.code ?? "") ? error.code : "cleanup_failed"}\n`);
  throw first;
}

export class Task {
  constructor(instance, connection, signal, cwd, environment) {
    this.instance = instance;
    this.connection = connection;
    this.signal = signal;
    this.fallback = !connection;
    this.closed = false;
    this.routes = { events: {}, hooks: [] };
    this.cwd = cwd ?? instance.cwd;
    this.environment = { ...(environment ?? instance.environment) };
  }
  async call(
    operation,
    signal = this.signal,
    timeoutMs = this.instance.options.timeoutMs,
  ) {
    if (signal !== null) {
      signal =
        this.signal && signal && this.signal !== signal
          ? AbortSignal.any([this.signal, signal])
          : (signal ?? this.signal);
    }
    signal?.throwIfAborted();
    if (this.closed || this.closing) throw new AwError("task_closed");
    if (this.fallback) return null;
    if (this.connectionError) throw this.connectionError;
    try {
      const response = await rpc(
        this.instance.options.endpoint,
        this.connection.identity,
        operation,
        timeoutMs,
        signal,
      );
      signal?.throwIfAborted();
      if (this.connectionError && !this.fallback) throw this.connectionError;
      return this.fallback ? null : response.result;
    } catch (error) {
      if (signal?.aborted) throw signal.reason;
      if (error.unavailable || error.code === "stale_service") {
        this.instance.lost(this.connection, error);
        if (this.fallback && error.unavailable) return null;
      }
      throw error;
    }
  }
  async open(deferAcknowledgement) {
    this.acknowledged = false;
    if (this.fallback) return;
    this.cwd = await realpath(this.cwd);
    const binding = await this.call({
      method: "open_scope",
      parent_id: this.connection.handle.binding.instance_id,
      pid: process.pid,
      cwd: this.cwd,
      environment: this.environment,
    });
    if (!binding) return;
    this.binding = binding;
    // Native factories may need the snapshot before they can install callbacks.
    this.acknowledgementDeferred = deferAcknowledgement;
    const routes = await this.call({
      method: "scope_policy",
      instance_id: binding.instance_id,
    });
    if (!routes && !this.fallback) throw new AwError("scope_policy_unavailable");
    if (routes) this.routes = routes;
    // Updates can change routes between tasks. Confirm the current snapshot.
    if (!this.fallback) {
      if ((await this.instance.options.install(this.routes)) !== true)
        throw new AwError("ready_not_confirmed");
      if (!deferAcknowledgement) await this.acknowledge();
    }
  }
  async acknowledge() {
    await this.call({
      method: "acknowledge_scope",
      instance_id: this.binding.instance_id,
    });
    this.acknowledgementDeferred = false;
    this.acknowledged = !this.fallback;
  }
  // Check local Scope validity before admitting work without an RPC.
  _activeScope() {
    const instance = this.instance;
    return Boolean(
      this.acknowledged && !this.acknowledgementDeferred && this.binding &&
      !this.closed && !this.closing && !this.fallback && !this.connectionError &&
      instance.state === "ready" && !instance.closed && !instance.detaching &&
      instance.tasks.has(this) && this.connection &&
      this.connection === instance.connection && !this.connection.released
    );
  }
  async invoke(hook, payload, signal = this.signal) {
    try {
      return await this.invokeStep(hook, payload, signal);
    } catch (error) {
      await this.abortEvent(hook, payload);
      throw error;
    }
  }
  async abortEvent(hook, payload) {
    try {
      await this.closeEvent(hook, payload);
    } catch (error) {
      // Normalization rejected this payload before the Service could open an event.
      if (error instanceof AwError && error.code === "sdk_input_invalid") return;
      // Uncertain cleanup affects only the Task that owns the event.
      this.connectionError = error;
    }
  }
  /** Drain an interrupted event independently of the caller's aborted signal. */
  async closeEvent(hook, payload) {
    if (this.closing) return this.closing;
    if (!this.binding || this.closed || this.fallback || this.connectionError)
      return;
    await this.call(
      {
        method: "sdk_callback",
        instance_id: this.binding.instance_id,
        event: hook.event,
        step_id: hook.step,
        native_input: payload,
        close: true,
      },
      null,
    );
  }
  async invokeStepRaw(hook, payload, signal, checkSnapshot) {
    signal?.throwIfAborted();
    if (this.closed || this.closing) throw new AwError("task_closed");
    if (this.fallback) return { ...neutral(), directive: undefined };
    let result = await this.call(
      {
        method: "sdk_callback",
        instance_id: this.binding.instance_id,
        event: hook.event,
        step_id: hook.step,
        native_input: payload,
        close: false,
      },
      signal,
      Math.max(this.instance.options.timeoutMs, (hook.budget_ms ?? 0) + 1000),
    );
    if (result?.approval_pending) {
      const op = { method: "approval_poll", instance_id: this.binding.instance_id,
        event_id: result.event_id, request_id: result.approval_pending,
        raw_input_json: payload.raw_input_json, cwd: payload.cwd };
      do {
        await approvalDelay(40, undefined, { signal: signal ?? undefined });
        checkSnapshot?.();
        result = await this.call(op, signal, 2000);
      } while (result?.approval_pending === op.request_id);
      if (result?.decision === "allow_once") {
        checkSnapshot?.();
        return { ...neutral(), approvalDecision: "allow_once", directive: result.directive, replacementJson: result.replacement_json };
      }
      if (result?.decision === "block") return { ...neutral(), code: 2, reasonCode: result.reason_code };
      throw new AwError("approval_closed");
    }
    if (!result) {
      if (this.fallback) return { ...neutral(), directive: undefined };
      throw new AwError("invalid_callback_response");
    }
    const bytes = (value) =>
      Array.isArray(value) &&
      value.length <= 1024 * 1024 &&
      value.every((byte) => Number.isInteger(byte) && byte >= 0 && byte <= 255);
    if (
      ![0, 2].includes(result.code) ||
      !bytes(result.stdout) ||
      !bytes(result.stderr)
    )
      throw new AwError("invalid_callback_response");
    return {
      code: result.code,
      stdout: Buffer.from(result.stdout),
      stderr: Buffer.from(result.stderr),
      directive: result.directive,
      replacementJson: result.replacement_json,
    };
  }
  async invokeStep(hook, payload, signal) {
    const { code, stdout, stderr, reasonCode, approvalDecision } = await this.invokeStepRaw(
      hook,
      payload,
      signal,
    );
    return { code, stdout, stderr, ...(reasonCode && { reasonCode }), ...(approvalDecision && { approvalDecision }) };
  }
  async invokeSemantic(hook, payload, signal = this.signal, checkSnapshot) {
    try {
      return await this.invokeStepRaw(hook, payload, signal, checkSnapshot);
    } catch (error) {
      await this.abortEvent(hook, payload);
      throw error;
    }
  }
  /** Emit from an installed semantic boundary and adopt block, rewrites and withholding. */
  async emit(event, payload, signal = this.signal, verifyNative, stringBinding = false) {
    signal?.throwIfAborted();
    if (this.closed || this.closing) throw new AwError("task_closed");
    if (this.instance.options.capabilities.adapter !== "sdk")
      throw new AwError("semantic_profile_required");
    if (!Object.hasOwn(this.instance.options.capabilities.events, event))
      throw new AwError("semantic_event_unavailable");
    const native = {
      ...structuredClone(payload),
      api_version: "aw-hook-source/v1",
      event,
    };
    let checkSnapshot;
    const interactive = this.routes.events?.[event]?.approval_timeout_ms;
    if (event === "permission.request" && !interactive)
      throw new AwError("approval_unavailable");
    const hooks = this.routes.hooks.filter((hook) => hook.event === event);
    if (event === "permission.request" &&
        hooks.every(h => !matchesTool(h.event_tools, native.name, native.native_name)))
      return { decision: "continue", coverage: "not_configured" };
    if (interactive || payload.raw_input_json !== undefined) {
      if (cloneStrictPlainJson(payload.input) === UNCLONEABLE)
        throw new AwError("approval_input_not_lossless");
      const logical = payload.raw_input_json === undefined
        ? encodeApprovalInput(native.input) : JSON.stringify(native.input);
      if (payload.raw_input_json !== undefined) {
        verifyNative?.();
        if (!jsonEqual(JSON.parse(payload.raw_input_json), native.input, (a, b) => a === b))
          throw new AwError("approval_snapshot_changed");
        // Only a string binding executes the original tokens. Object bindings
        // send their actual numbers for the Service's exact projection check.
        if (stringBinding) native.input = parseApprovalInput(payload.raw_input_json);
      }
      native.raw_input_json ??= logical;
      if (!Object.hasOwn(native, "cwd")) native.cwd = this.cwd;
      checkSnapshot = () => {
        verifyNative?.();
        if (JSON.stringify(payload.input) !== logical ||
            (payload.raw_input_json ?? logical) !== native.raw_input_json ||
            (Object.hasOwn(payload, "cwd") ? payload.cwd : this.cwd) !== native.cwd ||
            payload.name !== native.name || payload.call_id !== native.call_id || payload.session_id !== native.session_id)
          throw new AwError("approval_snapshot_changed");
      };
    }
    let updatedInput, replacementJson;
    let replacedResult = UNSET;
    for (const hook of hooks) {
      const response = await this.invokeSemantic(hook, native, signal, checkSnapshot);
      if (response.code === 2)
        return { decision: "block", coverage: "checked", ...(response.reasonCode && { reason_code: response.reasonCode }) };
      if (this.fallback) break;
      if (response.directive !== undefined) {
        const [kind, value] = parseSdkDirective(event, response.directive);
        if (kind === "withhold")
          return { decision: "withhold", coverage: "checked" };
        if (kind === "replace_input") {
          const raw = response.replacementJson ?? JSON.stringify(value);
          checkedReplacement(raw, value, stringBinding);
          updatedInput = value;
          if (stringBinding) replacementJson = raw;
        }
        else if (kind === "replace_result") replacedResult = value;
      }
    }
    if (interactive && this.fallback) throw new AwError("approval_unavailable");
    const reply = {
      decision: "continue",
      coverage: this.fallback
        ? "unavailable"
        : hooks.length
          ? "checked"
          : "not_configured",
    };
    if (updatedInput !== undefined) reply.updated_input = updatedInput;
    if (replacementJson !== undefined) reply.updated_input_json = replacementJson;
    if (replacedResult !== UNSET) reply.replaced_result = replacedResult;
    return reply;
  }
  async close() {
    if (this.closing) return this.closing;
    if (this.closed) return;
    // A failed release leaves the Scope uncertain. Stop local tool entry too.
    this.acknowledged = false;
    this.closing = this.release();
    try {
      await this.closing;
    } finally {
      this.closing = undefined;
    }
  }
  async release() {
    let failure;
    if (this.binding && !this.connection.released) {
      try {
        await rpc(
          this.instance.options.endpoint,
          this.connection.identity,
          {
            method: "release_instance",
            instance_id: this.binding.instance_id,
          },
          this.instance.options.timeoutMs,
        );
      } catch (error) {
        // Deferred native wiring can outlast the unacknowledged Scope lease.
        const expired =
          this.acknowledgementDeferred && error.code === "unknown_instance";
        const lost =
          this.connection !== this.instance.connection &&
          (error.unavailable || error.code === "stale_service");
        if (!expired && !lost) {
          failure = error;
          if (error.code === "stale_service")
            // The Service confirmed this registration is gone; retire it now.
            this.instance.lost(this.connection, error);
          else
            // An uncertain release fences only this Task; healthy siblings keep
            // the registration until they drain (below).
            this.connection.releaseError = error;
        }
      }
    }
    this.closed = true;
    this.instance.tasks.delete(this);
    // The registration still owns uncertain children. Release that root
    // through reconnect once its independent Tasks have finished.
    if (this.connection?.releaseError &&
        ![...this.instance.tasks].some(task => task.connection === this.connection))
      this.instance.lost(this.connection, this.connection.releaseError);
    if (failure) throw failure;
  }
}
