/** On-demand application-owned instrumentation over aw-hook-source/v1. */
import { AsyncLocalStorage } from "node:async_hooks";
import { randomUUID } from "node:crypto";
import { addAbortListener } from "node:events";
import {
  MessageChannel,
  receiveMessageOnPort,
  Worker,
} from "node:worker_threads";
import { checkAttachTimeout } from "./admission.mjs";
import { loadDescriptor } from "./deployment.mjs";
import { findSignal, lazyAsyncIterator, runProfileCall, runProfileFallback } from "./profile-call.mjs";
import {
  fieldValue,
  intersectHooks,
  parseFieldPath,
  validateProfile,
} from "./profile-eval.mjs";
import { ProfileSet } from "./profile-set.mjs";
import {
  openProfileConnection,
  packProfileError,
  profileStatus,
  unpackProfileError,
} from "./profile-connection.mjs";
import { selectsTool } from "./source-helpers.mjs";
import { SOURCE_PROTOCOL, sourceCapabilities } from "./source-profile.mjs";
import { AwError } from "./transport.mjs";

export { functionCodeSha256 } from "./profile-patch.mjs";

const cleanupTimeoutMs = 60_000;
const expiredReply = Symbol("Worker reply timeout");
const operationEvents = {
  sessionStart: "session.start",
  submit: "input.submit",
  beforeTool: "tool.before",
  afterTool: "tool.after",
  permissionRequest: "permission.request",
  turnStop: "turn.stop",
  sessionEnd: "session.end",
};
const profileToken = Symbol("verified instrumentation profile");
const unavailable = (cause) => new AwError("source_unavailable", { cause });
const cleanupUnconfirmed = (cause) =>
  new AwError("source_cleanup_unconfirmed", { cause });

function wireCapabilities(hooks, targets, onApprovalRequested) {
  // Method calls alone cannot prove a model send or compaction selection.
  if (hooks["model.before_request"] || hooks["compact.before"])
    throw new AwError("semantic_event_unavailable");
  const base = sourceCapabilities(Object.keys(hooks), {
    onApprovalRequested,
    replaceInput: hooks["tool.before"]?.effects.includes("replace_input"),
    replaceResult: hooks["tool.after"]?.effects.includes("replace_result"),
    withholdResult:
      hooks["tool.after"]?.failure_actions.includes("withhold_result"),
  });
  // A profile can present native prompts only at an installed permission hook.
  if (!hooks["permission.request"]) delete base.events["permission.request"];
  for (const [event, hook] of Object.entries(hooks))
    base.events[event] = base.events[event].filter((effect) =>
      hook.effects.includes(effect),
    );

  // A receiver can contain native state, private fields, or shared identities.
  // Input replacement is advertised only when it can rebuild call arguments.
  if (
    targets.some(
      (target) =>
        target.hooks["tool.before"] &&
        parseFieldPath(target.fields.input.from).root !== "arg",
    )
  )
    base.events["tool.before"] = base.events["tool.before"].filter(
      (effect) => effect !== "replace_input",
    );
  return base;
}

function deadline(promise, timeoutMs, ref = true) {
  let timer;
  const expired = new Promise((_, reject) => {
    timer = setTimeout(() => reject(cleanupUnconfirmed()), timeoutMs);
    if (!ref) timer.unref();
  });
  return Promise.race([promise, expired]).finally(() => clearTimeout(timer));
}

class WorkerConnection {
  constructor(options, checkInstalled, onTimeout) {
    this.onTimeout = onTimeout;
    const { port1, port2 } = new MessageChannel();
    this.wake = new Int32Array(new SharedArrayBuffer(4));
    this.checks = port1;
    this.confirm = (reply) => {
      try {
        checkInstalled();
        reply.postMessage(null);
      } catch (error) {
        reply.postMessage(packProfileError(error));
      } finally {
        reply.close();
      }
    };
    port1.on("message", this.confirm);
    port1.unref();
    const env = { ...process.env };
    delete env.AW_PROFILE_BOOTSTRAP;
    delete env.NODE_OPTIONS;
    this.worker = new Worker(new URL("./profile-worker.mjs", import.meta.url), {
      workerData: { options, checks: port2, wake: this.wake },
      transferList: [port2],
      execArgv: [],
      env,
    });
    this.pending = new Set();
    const fail = (cause) => {
      this.error ??= unavailable(cause);
      for (const reject of this.pending) reject(this.error);
    };
    this.worker.on("error", fail);
    this.worker.on("exit", () => fail());
    this.worker.unref();
  }

  request(operation, args, signal, timeoutMs, status, wait = false) {
    if (this.error) throw this.error;
    signal?.throwIfAborted();
    const { port1, port2 } = new MessageChannel();
    const unwrap = (reply) => {
      if (reply === expiredReply) {
        signal?.throwIfAborted();
        return this.onTimeout(operation, args, status);
      }
      const scope = status?.scope;
      // Revoke once, even if concurrent replies arrive out of order.
      if (scope && reply.fallback !== undefined) {
        scope.taskId = undefined;
        scope.fallback = reply.fallback;
      }
      if (reply.error) throw unpackProfileError(reply.error);
      return reply.value;
    };
    try {
      this.worker.postMessage({ operation, args, port: port2, wait }, [port2]);
      if (wait) {
        // The worker can need a live export check while this thread waits for RPC.
        // Sample before reading both queues so a concurrent post cannot lose its wakeup.
        const deadline = performance.now() + timeoutMs;
        for (;;) {
          const seen = Atomics.load(this.wake, 0);
          const check = receiveMessageOnPort(this.checks);
          if (check) {
            this.confirm(check.message);
            continue;
          }
          const reply = receiveMessageOnPort(port1);
          if (reply) return unwrap(reply.message);
          if (Atomics.wait(this.wake, 0, seen, deadline - performance.now()) === "timed-out") {
            port1.postMessage("cancel");
            return unwrap(expiredReply);
          }
        }
      }
    } catch (error) {
      port1.close();
      port2.close();
      throw error;
    } finally {
      if (wait) port1.close();
    }
    const { promise, resolve, reject } = Promise.withResolvers();
    this.pending.add(reject);
    port1.once("message", resolve);
    // Only an explicit teardown waiter should keep the host alive for cleanup.
    const cleanup = operation === "release" || operation === "close";
    if (cleanup) port1.unref();
    const pending = cleanup ? deadline(promise, cleanupTimeoutMs, false) : promise;
    // A live Worker can lose a reply without emitting error or exit. Bound only
    // the bridge exchange, never the application's work between two Hooks.
    const timer = !cleanup && timeoutMs !== undefined ? setTimeout(() => {
      port1.postMessage("cancel");
      resolve(expiredReply);
    }, timeoutMs) : undefined;
    const cancellation = signal && addAbortListener(signal, () => {
      port1.postMessage("cancel");
      // The Worker keeps each admitted call until its RPC drains. Closing
      // this port only ends the caller's wait.
      reject(operation === "prepare" ? unavailable(signal.reason) : signal.reason);
    });
    return pending
      .then(unwrap)
      .catch((error) => {
        if (signal?.aborted && error?.name === "AbortError") throw signal.reason;
        throw error;
      })
      .finally(() => {
        clearTimeout(timer);
        this.pending.delete(reject);
        port1.off("message", resolve);
        cancellation?.[Symbol.dispose]();
        port1.close();
      });
  }

  async close(timeoutMs) {
    try {
      await this.request("close", [{ timeoutMs }]);
    } finally {
      this.checks.off("message", this.confirm);
      this.checks.close();
      await this.worker.terminate();
    }
  }
}

function needsWorker(targets) {
  return targets.some(({ call }) => call === "sync" || call === "sync_iter");
}

export class ProfileSource {
  #patches;
  #availability;
  #profileDigests;
  #ledger = new Set();
  #cleanupFailure;
  #lastBridgeCode;
  #phase = "probed";
  #epoch = 0;
  #binding;
  #verification;
  #activation;
  #startup = new AbortController();
  #closing;
  #failure;

  constructor(token, profile, hooks, options, patches, digests) {
    if (token !== profileToken)
      throw new AwError("source_profile_probe_required");
    this.profile = profile;
    this.hooks = hooks;
    this.options = Object.freeze({ ...options });
    this.#availability = options.availability ?? "required";
    this.#profileDigests = digests;
    this.packageVersion = patches.packageVersion;
    this.#patches = patches;
    Object.freeze(this);
  }

  static probe(profile, options = {}) {
    return ProfileSource.probeSet([profile], options);
  }

  static async probeSet(profiles, options = {}, binding) {
    // Validate and hash the same snapshot even if a caller supplied a shared byte buffer.
    const inputs = Object.values(profiles).map(input => input instanceof Uint8Array ? Buffer.from(input) : input);
    const documents = inputs.map(validateProfile);
    if (!Array.isArray(profiles) && Object.keys(profiles).some((id, i) => documents[i].id !== id))
      throw new AwError("source_profile_binding_mismatch");
    const targets = Object.freeze(documents.flatMap((profile) => profile.targets));
    const document = Object.freeze({ ...documents[0], targets });
    if (
      document.targets.some(
        ({ hooks, fields }) => hooks["turn.stop"] && fields.output,
      )
    )
      throw new AwError("source_field_unavailable", {
        message: "turn.stop.output",
      });
    if (targets.some(target => target.hooks["permission.request"] && !target.fields.input))
      throw new AwError("source_field_unavailable", { message: "permission.request.input" });
    if (options.threadCarrier !== undefined || options.sessionEpoch !== undefined) {
      const { SessionCarrier, TidCarrier } = await import("./tid-carrier.mjs");
      const { threadCarrier, sessionEpoch } = options;
      if (!(threadCarrier instanceof SessionCarrier || threadCarrier instanceof TidCarrier) ||
          !(typeof sessionEpoch === "function" || (typeof sessionEpoch === "string" && sessionEpoch.trim())))
        throw new AwError("source_profile_invalid");
    }
    if (options.requireSessionField !== undefined && typeof options.requireSessionField !== "boolean")
      throw new AwError("source_profile_invalid", {
        message: "requireSessionField must be boolean",
      });
    if (options.requireSessionField && targets.some(({ fields }) => fields.session_id?.codec !== "text"))
      throw new AwError("source_field_unavailable", { message: "session_id" });
    const hooks = intersectHooks(document.targets);
    const capabilities = wireCapabilities(hooks, document.targets);
    if (
      !["required", "native_fallback"].includes(
        options.availability ?? "required",
      )
    )
      throw new AwError("availability_required");
    const patches = new ProfileSet(inputs, documents, targets, options);
    const digests = patches.registrationDigests(binding, capabilities);
    await patches.probe();
    return new ProfileSource(profileToken, document, hooks, options, patches, digests);
  }

  get state() {
    return this.#failure && !["draining", "closed"].includes(this.#phase)
      ? "poisoned"
      : this.#phase;
  }
  get activation_epoch() {
    return this.#epoch;
  }
  get lastBridgeCode() {
    return this.#lastBridgeCode;
  }
  get _hasCleanupFailure() {
    return Boolean(this.#cleanupFailure);
  }

  install() {
    if (this.#phase !== "probed")
      throw new AwError("source_profile_invalid_state");
    this.#patches.install(
      (...args) => this.#invoke(...args),
      (error) => this.#lazyFailure(error),
    );
    this.#phase = "installed";
    return this;
  }

  #lazyFailure(error) {
    this.#failure ??= error;
    throw unavailable(this.#failure);
  }

  verify() {
    if (this.#phase !== "installed" || this.#verification)
      throw new AwError("source_profile_invalid_state");
    this.#verification = this.#verifyInstalled();
    return this.#verification;
  }

  async #verifyInstalled() {
    try {
      if (this.#failure) throw unavailable(this.#failure);
      await this.#patches.verify();
      if (this.#phase !== "installed" || this.#failure)
        throw unavailable(this.#failure);
      this.#phase = "verified";
      return this;
    } catch (error) {
      if (this.#phase === "installed") {
        this.#failure ??= error;
        this.#phase = "closed";
        this.#patches.restore();
      }
      throw error;
    }
  }

  activate(options = {}, { waitForAttach = true } = {}) {
    if (this.#phase !== "verified")
      throw new AwError("source_profile_invalid_state");
    this.#phase = "activating";
    this.#activation = this.#open(options, waitForAttach)
      .then(() => {
        if (this.#phase !== "activating" || this.#failure)
          throw unavailable(this.#failure);
        this.#epoch++;
        this.#phase = "active";
        return this;
      })
      .catch((error) => {
        this.#failure ??= error;
        throw error;
      });
    return this.#activation;
  }

  async #open(options, waitForAttach) {
    const availability = this.#availability;
    const capabilities = wireCapabilities(this.hooks, this.profile.targets, options.onApprovalRequested);
    const interactive = Object.values(capabilities.events).some(effects => effects.includes("ask"));
    if (interactive && needsWorker(this.profile.targets)) throw new AwError("approval_requires_async_profile");
    if (this.hooks["permission.request"] && !capabilities.events["permission.request"].includes("ask"))
      throw new AwError("approval_presenter_required");
    const {
      endpoint,
      target,
      configFile,
      descriptorFile,
      cooperative = false,
      timeoutMs = 5000,
      reconnectMs,
      cwd,
      environment,
      sessionId,
    } = options;
    checkAttachTimeout(timeoutMs);
    const location = descriptorFile
      ? await loadDescriptor({
          descriptorFile,
          configFile,
          target,
          profile: {
            adapter: "sdk",
            version: SOURCE_PROTOCOL,
            entrypoint: "application",
          },
          requiresService: availability === "required",
        })
      : { endpoint, target, availability };
    if (
      typeof location.endpoint !== "string" ||
      typeof location.target !== "string"
    )
      throw new AwError("source_profile_connection_required");
    if (location.instrumentationProfiles)
      this.#profileDigests = this.#patches.registrationDigests(location.instrumentationProfiles, capabilities);
    const checkInstalled = () => {
      this.#startup.signal.throwIfAborted();
      if (this.#failure) throw unavailable(this.#failure);
      this.#patches.checkInstalled();
    };
    checkInstalled();
    this.#availability = location.availability;
    const request = {
      capabilities,
      cooperative,
      waitForAttach,
      connection: {
        ...(interactive && { onApprovalRequested: options.onApprovalRequested }),
        endpoint: location.endpoint,
        target: location.target,
        availability: location.availability,
        profileDigests: this.#profileDigests,
        cwd,
        environment,
        timeoutMs,
        ...(reconnectMs === undefined ? {} : { reconnectMs }),
      },
      session: { sessionId, timeoutMs, cwd, environment },
    };
    if (needsWorker(this.profile.targets)) {
      const worker = new WorkerConnection(request, checkInstalled, (operation, args, status) => {
        if (this.#availability !== "native_fallback" || !status?.scope.taskId ||
            (operation !== "afterTool" && operation !== "sessionEnd")) throw unavailable();
        const name = args[cooperative ? 1 : 0];
        const routes = status.routes.hooks.filter((hook) =>
          hook.event === operationEvents[operation] &&
          (operation !== "afterTool" || selectsTool(hook, name, "sdk")));
        if (!routes.length || !routes.every((hook) =>
          (hook.step === "$aw.observe" || hook.assurance === "best_effort") &&
          hook.on_error === "report" &&
          !hook.protects_result && !hook.replace_result && !hook.block && !hook.ask))
          throw unavailable();
        this.#lastBridgeCode = "source_unavailable";
        return { decision: "continue", coverage: "unavailable" };
      });
      this.#binding = { close: (timeoutMs) => worker.close(timeoutMs) };
      // Ready, open_scope, scope_policy and acknowledge_scope run in order.
      const scopeBudget = 3 * timeoutMs + 1000;
      const admissionBudget = timeoutMs + scopeBudget;
      const startup = AbortSignal.any([
        this.#startup.signal,
        AbortSignal.timeout(cooperative ? scopeBudget : admissionBudget),
      ]);
      const status = await worker.request("prepare", [], startup);
      const bind = (status, key) => {
        // A dispatch can run multiple Provider steps and wait for approval.
        const { hooks = [], events = {} } = status.routes ?? {};
        const base = 2 * timeoutMs + 1000;
        const budgets = new Map();
        for (const hook of hooks) {
          const { event } = hook;
          const prior = budgets.get(event) ?? base + (events[event]?.approval_timeout_ms ?? 0);
          budgets.set(event, prior + Math.max(timeoutMs, (hook.budget_ms ?? 0) + 1000));
        }
        return {
          ...status,
          dispatch: ([operation, ...args], { signal, sync }) =>
            worker.request(operation, key === undefined ? args : [key, ...args], signal,
              Math.min(2 ** 31 - 1, budgets.get(operationEvents[operation]) ?? base), status, sync),
        };
      };
      if (cooperative) {
        Object.assign(this.#binding, {
          acquire: (sync, signal) => {
            const key = randomUUID();
            const prepared = worker.request(
              "acquire", [key], signal, admissionBudget, undefined, sync,
            );
            const confirm = (status) => ({
              ...bind(status, key),
              backgroundRelease: !sync,
              release: () => worker.request("release", [key], undefined, scopeBudget, undefined, sync),
            });
            return sync ? confirm(prepared) : prepared.then(confirm);
          },
        });
      } else {
        Object.assign(this.#binding, bind(status));
      }
    } else {
      const { source, session, acquire } = await openProfileConnection(
        request,
        this.#startup.signal,
        checkInstalled,
      );
      const bind = (active) => ({
        ...profileStatus(active),
        dispatch: ([operation, ...args], { signal }) => {
          const options = { ...args.at(-1), signal };
          return active[operation](...args.slice(0, -1), options);
        },
      });
      this.#binding = { close: (timeoutMs) => source.close({ timeoutMs }) };
      if (acquire) {
        this.#binding.acquire = async (_, signal) => {
          const active = await acquire(signal);
          return { ...bind(active), release: () => active.close() };
        };
      } else {
        Object.assign(this.#binding, bind(session));
      }
    }
  }

  #invoke(target, original, receiver, args, getCurrent, newTarget) {
    // Scope acquisition and the first iterator read can both run after the caller resumes.
    const { fields } = target;
    const cooperative = Boolean(this.#binding?.acquire);
    const deferredTool = fields.tool_name && (cooperative || target.call === "async_iter");
    let entry;
    if (this.#phase === "active" && (this.options.requireSessionField || deferredTool)) {
      const context = { receiver, args };
      entry = {
        cooperative,
        sessionId: fieldValue(fields.session_id, context),
        callId: fieldValue(fields.call_id, context),
        toolName: fieldValue(fields.tool_name, context),
      };
    }
    const call = () =>
      this.#call(target, original, receiver, args, getCurrent, newTarget, entry);
    if (
      target.call === "async_iter" &&
      this.#phase === "active" &&
      !this.#failure &&
      !this.#binding.scope?.fallback &&
      !newTarget
    ) {
      return lazyAsyncIterator(AsyncLocalStorage.bind(call));
    }
    return call();
  }

  #call(target, original, receiver, args, getCurrent, newTarget, entry) {
    const ended = ["draining", "closed"].includes(this.#phase);
    const pending = this.#profileDigests && !this.#epoch;
    if (this.#failure || ((ended || pending) && this.#availability === "required"))
      throw unavailable(this.#failure);
    const fn = getCurrent();
    const callNative = (callArgs) =>
      newTarget
        ? Reflect.construct(fn, callArgs, newTarget)
        : Reflect.apply(fn, receiver, callArgs);
    const fallback = () => runProfileFallback(target, () => callNative(args));
    if (ended) return fallback();
    this.#patches.verifyCurrent(target, original, fn);
    if (!this.#epoch || this.#binding.scope?.fallback) return fallback();
    if (newTarget && target.call !== "sync")
      throw new AwError("source_verify_call_shape");
    const { promise, resolve } = Promise.withResolvers();
    this.#ledger.add(promise);
    let binding, finishing;
    const finish = () => {
      const done = () => {
        this.#ledger.delete(promise);
        resolve();
      };
      const failed = (error) => {
        this.#cleanupFailure ??= error;
        if (!binding?.backgroundRelease) throw cleanupUnconfirmed(error);
      };
      try {
        const pending = binding?.release?.();
        if (pending?.then) {
          finishing = pending.catch(failed).finally(done);
          finishing.catch(() => {});
          return finishing;
        }
      } catch (error) {
        failed(error);
      } finally {
        if (!finishing) {
          finishing = Promise.resolve();
          done();
        }
      }
    };
    const release = (cleanupError) => {
      if (cleanupError) this.#cleanupFailure ??= cleanupError;
      const pending = finishing ?? finish();
      // The ledger still tracks background release through its final reply.
      if (!binding?.backgroundRelease) return pending;
    };
    const start = (active) => {
      binding = active;
      if (binding.scope.fallback) {
        const pending = release();
        const resume = () => {
          binding.nativeSignal?.throwIfAborted();
          return fallback();
        };
        return pending?.then ? pending.then(resume) : resume();
      }
      return runProfileCall({
        target, receiver, args, options: this.options, binding, callNative, release, entry,
      });
    };
    const sync = target.call === "sync" || target.call === "sync_iter";
    try {
      if (!this.#binding.acquire) return start(this.#binding);
      const signal = sync ? undefined : findSignal(receiver, args, target, this.options.resolveSignal);
      const wait = signal ? AbortSignal.any([this.#startup.signal, signal]) : this.#startup.signal;
      const active = this.#binding.acquire(sync, wait);
      if (active?.then) return active.then((binding) => {
        binding.nativeSignal = signal;
        return start(binding);
      }, (error) => {
        release();
        throw error;
      });
      return start(active);
    } catch (error) {
      release();
      if (target.call === "async") return Promise.reject(error);
      throw error;
    }
  }

  async teardown(timeoutMs = 5000, { ref = true } = {}) {
    checkAttachTimeout(timeoutMs, 1);
    if (!this.#closing) {
      this.#phase = "draining";
      this.#startup.abort(unavailable());
      try {
        this.#patches.restore();
      } catch (error) {
        this.#cleanupFailure ??= error;
      }
      this.#closing = (async () => {
        try {
          await this.#verification?.catch(() => {});
          await this.#activation?.catch(() => {});
          await Promise.all(this.#ledger);
          await this.#binding?.close(cleanupTimeoutMs);
        } catch (error) {
          this.#cleanupFailure ??= error;
          throw error;
        } finally {
          this.#phase = "closed";
        }
        if (this.#cleanupFailure) throw this.#cleanupFailure;
      })();
      // Cleanup can fail after every caller has stopped waiting.
      this.#closing.catch(() => {});
    }
    try {
      await deadline(this.#closing, timeoutMs, ref);
    } catch (error) {
      if (error.code === "source_cleanup_unconfirmed") throw error;
      throw cleanupUnconfirmed(error);
    }
  }
}

export const probe = ProfileSource.probe;
