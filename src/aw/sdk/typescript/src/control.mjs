/** Single application-owned control loop; intents never confer CLI ownership. */
import { randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import { isDeepStrictEqual } from "node:util";
import { AwError, diagnostics, rpc, sameIdentity } from "./transport.mjs";

const VERSION = "aw-sdk-control/v1";
export async function processOwner() {
  const stat = await readFile("/proc/self/stat", "utf8");
  const ticks = stat.slice(stat.lastIndexOf(")") + 1).trim().split(/\s+/)[19];
  return { pid: process.pid, start_ticks: ticks };
}

export class Controller {
  constructor(instance, automatic) {
    this.instance = instance;
    this.enabled = automatic;
    this.stopped = false;
    this.running = this.loop();
  }
  stop() {
    this.stopping ??= this.finish().finally(() => {
      this.finished = true;
    });
    return this.stopping;
  }
  async finish() {
    this.stopped = true;
    clearTimeout(this.timer);
    this.wake?.();
    await this.running;
    if (this.identity && this.instance.controlKey) {
      try {
        await this.call({ action: "withdraw", key: this.instance.controlKey });
      } catch (error) {
        if (!error.unavailable && error.code !== "stale_service") throw error;
      }
    }
  }
  async loop() {
    while (!this.stopped) {
      const connection = this.instance.connection;
      try {
        await this.cycle();
      } catch (error) {
        if (error.unavailable && connection && this.instance.connection === connection)
          this.instance.lost(connection, error);
        if (!error.unavailable && error.code !== "stale_service") {
          this.instance.lastError = error;
          this.enabled = false;
          if (error.code === "sdk_control_unsupported") this.stopped = true;
        }
      }
      if (!this.stopped)
        await new Promise((resolve) => {
          this.wake = resolve;
          this.timer = setTimeout(
            resolve,
            Math.min(this.instance.options.reconnectMs, 1000),
          );
          this.timer.unref();
        });
    }
  }
  async call(command) {
    const o = this.instance.options;
    return (
      await rpc(
        o.endpoint,
        this.identity,
        { method: "sdk_control", command },
        o.timeoutMs,
      )
    ).result;
  }
  async poll() {
    const instance = this.instance,
      o = instance.options;
    const discovery = await rpc(
      o.endpoint,
      null,
      { method: "status" },
      o.timeoutMs,
    );
    if (discovery.result.sdk_control_protocol !== VERSION)
      throw new AwError("sdk_control_unsupported");
    if (!sameIdentity(this.identity, discovery.identity)) {
      if (
        instance.connection &&
        !sameIdentity(instance.connection.identity, discovery.identity)
      ) {
        instance.lost(instance.connection);
      }
      this.active = undefined;
      this.identity = discovery.identity;
    }
    if (!instance.controlKey) {
      const owner = await processOwner();
      instance.controlKey = { request_id: randomUUID(), owner };
    }
    const connection = instance.connection;
    const poll = {
      action: "poll",
      key: instance.controlKey,
      target: o.target,
      availability: o.availability,
      handle: connection?.handle ?? null,
    };
    try {
      return await this.call(poll);
    } catch (error) {
      if (!connection || error.code !== "sdk_control_not_ready") throw error;
      // A closing registration can still own work. Only retire a confirmed terminal handle.
      const { result } = await rpc(o.endpoint, connection.identity, {
        method: "registration",
        command: { action: "query", key: connection.handle.key },
      }, o.timeoutMs);
      if (instance.connection !== connection || !isDeepStrictEqual(result.handle, connection.handle) ||
          !["released", "expired"].includes(result.state)) throw error;
      connection.released = true;
      instance.lost(connection, error);
      // Read any pending detach before the normal reconnect path runs.
      return this.call({ ...poll, handle: null });
    }
  }
  async cycle() {
    const instance = this.instance;
    let snapshot;
    try {
      snapshot = await this.poll();
      this.pollFailed = false;
    } catch (error) {
      if (error.unavailable || error.code === "stale_service" || error.code === "sdk_control_unsupported")
        throw error;
      // A failed discovery poll says nothing about installed Task policy.
      // Keep the existing reconnect intent and retry on the next control tick.
      if (!this.pollFailed) diagnostics.write("AW attachment control poll failed\n");
      this.pollFailed = true;
      return;
    }
    instance.applicationId = snapshot.application_id;
    const request = snapshot.request;
    if (this.stopped) return;
    if (this.active && this.active.request_id !== request?.request_id) {
      if (!this.active.wasReady) await instance.detachControl();
      this.enabled = this.active.wasEnabled;
      this.active = undefined;
    }
    if (
      request?.state === "pending" ||
      (this.active?.request_id === request?.request_id &&
        request?.state === "completed")
    ) {
      this.active ??= {
        ...request,
        wasReady: instance.state === "ready",
        wasEnabled: this.enabled,
      };
      await this.apply(this.active);
    } else if (this.active) {
      if (!this.active.wasReady) await instance.detachControl();
      this.enabled = this.active.wasEnabled;
      this.active = undefined;
    } else if (this.enabled) {
      await instance.connect();
    }
  }
  async acknowledge(request, handle = null, error = null) {
    return this.call({
      action: "acknowledge",
      key: this.instance.controlKey,
      request_id: request.request_id,
      handle,
      error,
    });
  }
  async apply(request) {
    const instance = this.instance;
    try {
      if (request.intent === "attach") {
        instance.confirmControl = (connection) =>
          this.acknowledge(request, connection.handle);
        if (instance.state === "ready") {
          await instance.options.checkInstalled?.();
          await this.acknowledge(request, instance.connection.handle);
        } else if (!(await instance.connect())) return;
        this.enabled = true;
      } else {
        if ([...instance.tasks].some((task) => !task.closed && !task.fallback))
          throw new AwError("sdk_control_busy");
        await instance.detachControl();
        await this.acknowledge(request);
        this.enabled = false;
      }
      this.active = undefined;
    } catch (error) {
      if (error.unavailable || error.code === "stale_service") return;
      if (!request.wasReady) await instance.detachControl();
      if (!error.code?.startsWith("sdk_control_")) instance.lastError = error;
      this.enabled = request.wasEnabled;
      try {
        await this.acknowledge(
          request,
          null,
          /^[A-Za-z0-9_.:-]{1,128}$/.test(error.code ?? "")
            ? error.code
            : "sdk_control_failed",
        );
      } catch (failure) {
        if (failure.unavailable) throw failure;
        if (
          ![
            "sdk_control_request_expired",
            "sdk_control_request_unknown",
          ].includes(failure.code)
        )
          throw failure;
      }
      this.active = undefined;
    } finally {
      instance.confirmControl = undefined;
    }
  }
}

export function scheduleReleaseRetry(
  instance,
  delayMs = Math.min(instance.options.reconnectMs, 1000),
) {
  if (
    instance.closed ||
    instance.releasePaused ||
    !instance.releases.size ||
    instance.releaseTimer
  )
    return;
  instance.releaseTimer = setTimeout(() => {
    instance.releaseTimer = undefined;
    if (!instance.closed && !instance.releasePaused)
      void retryPendingReleases(instance);
  }, delayMs);
  instance.releaseTimer.unref();
}

export function retryPendingReleases(instance, { allowPaused = false } = {}) {
  if (instance.closed || !instance.releases.size) return Promise.resolve();
  instance.reconciling ??= (async () => {
    const limit = Math.min(instance.releases.size, 4);
    for (let i = 0; i < limit && !instance.closed; i++) {
      if (instance.releasePaused && !allowPaused) break;
      const [task] = instance.releases;
      if (!task) break;
      try {
        await task.close();
      } catch {
        // Yield on the first failing release so slow timeouts never compound.
        break;
      }
    }
  })().finally(() => {
    instance.reconciling = undefined;
    if (!instance.closed && instance.releases.size) scheduleReleaseRetry(instance);
  });
  return instance.reconciling;
}

export function retireIfDrained(instance, connection) {
  if (!connection || connection.released) return;
  if ([...instance.tasks].some((task) => task.connection === connection)) return;
  const pending = [...instance.releases].find((task) => task.connection === connection);
  const error = connection.releaseError ?? pending?.pendingReleaseError;
  if (error) instance.lost(connection, error);
}

export async function releaseTask(task) {
  const connection = task.connection;
  if (task.closed || !task.binding || connection?.released) {
    task.finalizeRelease();
    return;
  }
  const { identity } = connection;
  const scopeId = task.binding.instance_id;
  if (task.instance.connection && !sameIdentity(task.instance.connection.identity, identity)) {
    task.finalizeRelease();
    return;
  }
  const uncertain = task.uncertainRelease;
  let failure;
  let confirmedGone = false;
  try {
    if (uncertain && !sameIdentity(uncertain.identity, identity))
      throw new AwError("stale_service");
    if (task.pendingReleaseError) {
      const discovery = await rpc(
        task.instance.options.endpoint,
        null,
        { method: "status" },
        task.instance.options.timeoutMs,
      );
      if (!sameIdentity(discovery.identity, identity))
        throw new AwError("stale_service");
    }
    await rpc(
      task.instance.options.endpoint,
      identity,
      { method: "release_instance", instance_id: scopeId },
      task.instance.options.timeoutMs,
    );
    confirmedGone = true;
  } catch (error) {
    if ((error.unavailable && error.requestSent) || error.code === "instance_release_timeout")
      task.uncertainRelease = { identity: structuredClone(identity), scopeId };
    // Deferred native wiring can outlast the unacknowledged Scope lease.
    const expired =
      task.acknowledgementDeferred && error.code === "unknown_instance";
    const alreadyReleased =
      error.code === "unknown_instance" &&
      (connection.released ||
        (uncertain?.scopeId === scopeId && sameIdentity(uncertain.identity, identity)));
    const superseded =
      connection !== task.instance.connection &&
      (error.code === "stale_service" ||
        (error.unavailable && connection !== task.instance.retired));
    if (expired || alreadyReleased || superseded) {
      confirmedGone = true;
    } else {
      failure = error;
      if (error.code === "stale_service") {
        confirmedGone = true;
        task.instance.lost(connection, error);
      } else if (error.code === "unknown_instance" || error.code === "audit_unavailable") {
        confirmedGone = true;
        connection.releaseError = error;
      }
    }
  }
  task.instance.tasks.delete(task);
  if (!confirmedGone && !connection.released && !task.closed) {
    task.environment = {};
    task.pendingReleaseError = failure;
    task.instance.releases.delete(task);
    task.instance.releases.add(task);
    scheduleReleaseRetry(task.instance);
    retireIfDrained(task.instance, connection);
    throw failure;
  }
  task.finalizeRelease();
  retireIfDrained(task.instance, connection);
  if (failure) throw failure;
}

/** Cancellation first, then stage order; later failures are reported by category only. */
export function throwCleanup(failures) {
  const errors = failures.filter(Boolean);
  if (!errors.length) return;
  const first = errors.find((error) => error?.name === "AbortError") ?? errors[0];
  for (const error of errors)
    if (error !== first)
      diagnostics.write(`AW cleanup error suppressed; cause=${
        /^[A-Za-z0-9_.:-]{1,128}$/.test(error?.code ?? "") ? error.code : "cleanup_failed"}\n`);
  throw first;
}

/** Run every cleanup stage, then report the earliest unresolved failure. */
export async function shutdownInstance(instance) {
  let stopped;
  try {
    await instance.stop();
    await instance.controller?.stop();
  } catch (error) {
    stopped = error;
  }
  if (instance.connecting) await instance.connecting.catch(() => {});
  if (instance.reconciling) await instance.reconciling.catch(() => {});
  const tasks = [...new Set([...instance.tasks, ...instance.releases])];
  const releases = await Promise.allSettled(tasks.map((task) => task.close()));
  const connection =
    instance.connection ??
    instance.retired ??
    (instance.pending?.handle ? instance.pending : undefined);
  instance.state = "closed";
  let released;
  if (connection) {
    try {
      await instance.releaseRegistration(connection);
    } catch (error) {
      released = error;
    }
  }
  // A confirmed root release drains children bound to the same registration.
  const children = [];
  for (let index = 0; index < releases.length; index++) {
    const result = releases[index];
    if (result.status !== "rejected") continue;
    const task = tasks[index];
    if (connection?.released && task.connection === connection) {
      try {
        await task.close();
      } catch (failure) {
        children.push(failure);
      }
    } else {
      children.push(result.reason);
    }
  }
  if (!released) instance.connection = instance.retired = instance.pending = undefined;
  else if (released.unavailable && !stopped && !children.length) {
    // Offline shutdown is best effort. Retain the handle for a later close.
    diagnostics.write("AW registration release pending\n");
    return;
  }
  throwCleanup([stopped, ...children, released]);
}

export async function releaseRegistration(instance, connection, attempt) {
  const { result } = await rpc(
    instance.options.endpoint,
    connection.identity,
    {
      method: "registration",
      command: { action: "release", handle: connection.handle },
    },
    instance.options.timeoutMs,
    undefined,
    attempt,
  );
  if (result?.state !== "released" || !isDeepStrictEqual(result.handle, connection.handle))
    throw new AwError("release_not_confirmed");
  connection.released = true;
}
