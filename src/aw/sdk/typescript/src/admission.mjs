/** Bounded readiness and one immutable Task at an installed protection boundary. */
import { addAbortListener } from "node:events";
import { setTimeout as delay } from "node:timers/promises";
import { AwError, diagnostics } from "./transport.mjs";

export function checkAttachTimeout(value, minimum = 100) {
  if (!Number.isInteger(value) || value < minimum || value > 60000)
    throw new AwError("invalid_attach_timeout");
}

function checkReadiness(instance) {
  if (instance.closed) throw new AwError("instance_closed");
  const error = instance.lastError;
  if (error && !(error instanceof AwError && error.unavailable)) throw error;
}

/** Report one attachment fault by code only; payloads and credentials stay private. */
export function reportAttachmentFault(instance, error) {
  const code = /^[A-Za-z0-9_.:-]{1,128}$/.test(error?.code ?? "") ? error.code : "attachment_failed";
  if (instance.reportedFault === code) return;
  instance.reportedFault = code;
  diagnostics.write(`AW attachment degraded; cause=${code}\n`);
}

/**
 * A side attachment keeps native work running on an AW fault; the caller then
 * applies its unknown-policy restrictions. Only cancellation and closure
 * propagate. Managed launches and installers use strict prepare() instead.
 */
export function degradesAttachment(instance, error) {
  if (error?.name === "AbortError" || instance.closed) return false;
  reportAttachmentFault(instance, error);
  return true;
}

export class Admission {
  constructor(
    instance,
    { events, timeoutMs = 5000, cwd, environment, deferAcknowledgement, toolPolicy },
  ) {
    checkAttachTimeout(timeoutMs);
    if (
      !Array.isArray(events) ||
      events.some(
        (event) => !Object.hasOwn(instance.options.capabilities.events, event),
      )
    )
      throw new AwError("admission_event_unavailable");
    this.instance = instance;
    this.options = {
      events: [...new Set(events)],
      timeoutMs,
      cwd,
      environment: environment && { ...environment },
      deferAcknowledgement,
    };
    this.controller = new AbortController();
    // Native Sources install these callbacks before the Task routes are available.
    if (toolPolicy) {
      const hooks = Object.entries(toolPolicy).flatMap(([event, modes]) =>
        Object.entries(modes).map(([assurance, step_tools]) => ({
          event, assurance, step_tools, step: assurance, budget_ms: 55000,
          on_error: assurance === "best_effort" ? "report" :
            event === "tool.after" ? "withhold_result" : "block",
        })));
      this.startupRoutes = { events: {}, hooks, explicit_hooks: true, nativeFallback: instance.options.availability === "native_fallback" };
    }
    this.initial = {
      events: {},
      hooks: [...(this.startupRoutes?.hooks ?? []), ...this.options.events.filter(
        event => !this.startupRoutes || !event.startsWith("tool."),
      ).map((event) => ({
        event,
        budget_ms: 55000 + timeoutMs,
      }))],
    };
  }
  get fallback() {
    return this.task?.fallback ?? false;
  }
  /** Only the current, acknowledged Task can authorize new attached work. */
  get attached() {
    return !this.controller.signal.aborted && Boolean(this.task?._activeScope());
  }
  /** An absent snapshot must be handled at the native protection boundary. */
  async prepareAttached(signal) {
    signal?.throwIfAborted();
    this.controller.signal.throwIfAborted();
    try {
      // After the first bounded wait, let the controller recover in the
      // background. Never change the snapshot of an already started Task.
      if (!this.preparing && !this.skippedAttachment && this.instance.attachmentUnavailable &&
          this.instance.state !== "ready" && !this.instance.confirming) {
        checkReadiness(this.instance);
        this.skippedAttachment = true;
      }
      if (this.skippedAttachment) return undefined;
      await this.prepare(signal);
    } catch (error) {
      signal?.throwIfAborted();
      this.controller.signal.throwIfAborted();
      if (error instanceof AwError && error.unavailable ||
          this.readinessTimeout && error === this.readinessTimeout) {
        this.instance.attachmentUnavailable = true;
        diagnostics.write("AW attachment unavailable for this task\n");
        return undefined;
      }
      // Deployment errors stay distinct from transport loss: they keep
      // lastError and stop reconnects, but do not refuse native work.
      if (!degradesAttachment(this.instance, error)) throw error;
      this.diagnostic = error;
      return undefined;
    }
    signal?.throwIfAborted();
    this.controller.signal.throwIfAborted();
    const task = this.task;
    if (this.attached || (task.acknowledgementDeferred && !task.fallback && !task.connectionError))
      this.attachedRoutes = task.routes;
    // Optional input admission can time out into a detached Task without throwing.
    if (task.fallback) this.instance.attachmentUnavailable = true;
    return this.attachedRoutes;
  }
  get routes() {
    return this.task?.routes ?? this.initial;
  }
  prepare(signal) {
    signal?.throwIfAborted();
    this.controller.signal.throwIfAborted();
    this.preparing ??= this.open();
    if (!signal) return this.preparing;
    return new Promise((resolve, reject) => {
      const listener = addAbortListener(signal, () => reject(signal.reason));
      this.preparing.then(
        (value) => {
          listener[Symbol.dispose]();
          resolve(value);
        },
        (error) => {
          listener[Symbol.dispose]();
          reject(error);
        },
      );
    });
  }
  async open() {
    const required = this.instance.options.availability === "required";
    if (required || (!this.startupRoutes && this.options.events.includes("input.submit"))) {
      const deadline = AbortSignal.timeout(this.options.timeoutMs);
      const bounded = AbortSignal.any([this.controller.signal, deadline]);
      while (this.instance.state !== "ready") {
        checkReadiness(this.instance);
        try {
          await delay(10, undefined, { signal: bounded });
        } catch (error) {
          this.controller.signal.throwIfAborted();
          if (!deadline.aborted || error.cause !== deadline.reason) throw error;
          checkReadiness(this.instance);
          if (!required) break;
          // Preserve prepare()'s AbortError while identifying our own deadline.
          this.readinessTimeout = error;
          throw error;
        }
      }
    }
    this.controller.signal.throwIfAborted();
    this.task = await this.instance.task({
      signal: this.controller.signal,
      cwd: this.options.cwd,
      environment: this.options.environment,
      deferAcknowledgement: this.options.deferAcknowledgement,
    });
  }
  async emit(event, payload, signal) {
    await this.prepare(signal);
    return this.task.emit(event, payload, signal);
  }
  invoke(hook, payload, signal) {
    return this.task.invoke(hook, payload, signal);
  }
  abortEvent(hook, payload) {
    return this.task?.abortEvent(hook, payload);
  }
  cancel() {
    this.controller.abort();
  }
  /** Native work has its own outcome, including its own cancellation. */
  async closeAttached() {
    try { await this.close(); }
    catch { diagnostics.write("AW attached task release failed\n"); }
  }
  close() {
    this.closing ??= (async () => {
      this.cancel();
      try {
        await this.preparing;
      } catch {
        /* Preserve the admission failure. */
      }
      await this.task?.close();
    })();
    return this.closing;
  }
}
