/** Attribute a trusted, synchronous Linux tool operation to its AW session. */
import { createHash } from "node:crypto";
import { closeSync, constants, fstatSync, openSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { isAbsolute } from "node:path";
import { types } from "node:util";
import { AwError, Task } from "./client.mjs";
import { parseExactJson } from "./transport.mjs";
import { AsyncPublication } from "./async-publication.mjs";
import { takeWorkerBinding } from "./profile-call.mjs";

function parseRegistry(fd) {
  let registry;
  try {
    registry = JSON.parse(readFileSync(fd, "utf8"));
  } catch (cause) {
    throw new AwError("invalid_session_registry", { cause });
  }
  const limit = registry?.next_slot;
  const sessions = registry?.sessions;
  if (!["aw-sec-session-registry/v1alpha1", "aw-sec-session-registry/v1alpha2"].includes(registry?.version) ||
      !Number.isInteger(limit) || limit < 1 || limit > 2 ** 32 ||
      !sessions || typeof sessions !== "object" || Array.isArray(sessions))
    throw new AwError("invalid_session_registry");
  const used = new Set();
  for (const row of Object.values(sessions)) {
    if (!Number.isInteger(row?.slot) || row.slot <= 0 || row.slot >= limit ||
        used.has(row.slot) || typeof row.active !== "boolean" ||
        (row.pending !== undefined && typeof row.pending !== "boolean"))
      throw new AwError("invalid_session_registry");
    used.add(row.slot);
  }
  return sessions;
}

function deferred(fn) {
  return types.isAsyncFunction(fn) || types.isGeneratorFunction(fn) ||
    Object.prototype.toString.call(fn) !== "[object Function]";
}

// A synchronous wrapper can still return a rejected promise. The caller gets
// the synchronous contract error and cannot handle that promise itself.
function discardPromise(result) {
  if (types.isPromise(result)) Promise.prototype.then.call(result, undefined, () => {});
}

function eager(result) {
  if (typeof result?.then === "function" || typeof result?.next === "function" ||
      typeof result?.[Symbol.asyncIterator] === "function") {
    discardPromise(result);
    throw new AwError("tid_carrier_unsupported_tool");
  }
  return result;
}

function taskBinding(task) {
  if (!(task instanceof Task) || !task._activeScope())
    throw new AwError("tid_carrier_session_unacknowledged");
  task.signal?.throwIfAborted();
  return {
    cwd: task.cwd,
    adapter: task.instance.options.capabilities.adapter,
    binding_id: task.instance.options.target,
    instance_id: task.connection.handle.binding.instance_id,
  };
}

function identity(task, sessionId, sessionEpoch) {
  const binding = takeWorkerBinding(task) ?? taskBinding(task);
  const expected = { ...binding, session_epoch: sessionEpoch };
  if ([sessionId, ...Object.values(expected)].some((v) => typeof v !== "string" || !v.trim()))
    throw new AwError("tid_carrier_binding_mismatch");
  return expected;
}

function checkSessionKey(key) {
  if (typeof key !== "string" || !/\P{White_Space}/u.test(key) ||
      /\p{Cc}/u.test(key) || !key.isWellFormed() || Buffer.byteLength(key) > 256)
    throw new AwError("tid_carrier_binding_mismatch");
}

function keyIdentity(task, sessionKey) {
  const binding = taskBinding(task);
  if (Object.values(binding).some((v) => typeof v !== "string" || !v.trim()))
    throw new AwError("tid_carrier_binding_mismatch");
  checkSessionKey(sessionKey);
  return Object.freeze({ instanceId: binding.instance_id, sessionKey });
}

function captureScope(task, instanceId) {
  const { instance, binding, connection, signal } = task;
  const scopeId = binding.instance_id;
  if (!validId(scopeId)) throw new AwError("tid_carrier_binding_mismatch");
  const { handle } = connection;
  const root = handle.binding;
  // A replacement must never renew a retained dispatch, even with the same IDs.
  let valid = true;
  return () => valid &&= task.instance === instance && task.signal === signal &&
    !signal?.aborted && task.connection === connection && task.binding === binding &&
    binding.instance_id === scopeId && connection.handle === handle && handle.binding === root &&
    root.instance_id === instanceId && task._activeScope();
}

function addon() {
  try {
    return createRequire(import.meta.url)("./tid-carrier.node");
  } catch (cause) {
    throw new AwError("tid_carrier_native_unavailable", {
      message: "Compile the optional tid-carrier.c addon beside tid-carrier.mjs",
      cause,
    });
  }
}

/** Borrow a per-process table FD. Publish directly on this worker's thread. */
export function createSessionWriter(fd) {
  if (!Number.isInteger(fd) || fd < 0 || fd > 0x7fffffff)
    throw new AwError("tid_carrier_invalid_fd");
  const write = addon()(fd, true);
  function publish(identity) {
    if (identity === null) return write(null);
    const bytes = Buffer.alloc(1008);
    function field(text, offset, size) {
      if (typeof text !== "string" || !/[^\s\u0085\u001c-\u001f]/u.test(text) || text.includes("\0") ||
          !text.isWellFormed() || Buffer.byteLength(text) > size)
        throw new AwError("tid_carrier_binding_mismatch");
      bytes.write(text, offset, size);
    }
    field(identity.instanceId, 0, 256);
    field(identity.sessionId, 256, 512);
    field(identity.sessionEpoch, 768, 240);
    return write(bytes);
  }
  publish.close = () => write();
  return publish;
}

export class TidCarrier {
  #open;
  #run;
  #registry;

  /** Borrow a descriptor from the trusted launcher during construction. */
  static fromFd(fd, registryPath) {
    if (!Number.isInteger(fd) || fd < 0 || fd > 0x7fffffff)
      throw new AwError("tid_carrier_invalid_fd");
    return new TidCarrier(fd, registryPath);
  }

  static fromBpfPin(pin, registryPath) {
    return new TidCarrier(pin, registryPath, true);
  }

  /** File-backed ABI fixture. Does not provide kernel enforcement. */
  static fromMmapFile(file, registryPath) {
    return new TidCarrier(file, registryPath, false);
  }

  constructor(source, registryPath, pinned) {
    if ((pinned !== undefined && !isAbsolute(source)) || !isAbsolute(registryPath))
      throw new AwError("tid_carrier_path_must_be_absolute");
    this.#registry = registryPath;
    const native = addon();
    // Path callers can provision the map before the first admitted tool.
    // A borrowed FD is valid only for the duration of this constructor.
    if (pinned === undefined) this.#run = native(source, pinned);
    else this.#open = () => native(source, pinned);
  }

  close() {
    this.#run?.();
    this.#open = this.#run = undefined;
  }

  #row(sessionId, instanceId) {
    const fd = openSync(this.#registry, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    try {
      const stat = fstatSync(fd, { bigint: true });
      if (!stat.isFile() || stat.uid !== BigInt(process.geteuid()) || (stat.mode & 0o7777n) !== 0o600n)
        throw new AwError("tid_carrier_private_file_required");
      const sessions = parseRegistry(fd);
      const key = `${instanceId}\0${sessionId}`;
      if (Object.hasOwn(sessions, key)) return sessions[key];
      return Object.hasOwn(sessions, sessionId) ? sessions[sessionId] : undefined;
    } finally {
      closeSync(fd);
    }
  }

  /** The caller must keep all attributed work on this thread until fn returns. */
  runToolSync(task, sessionId, sessionEpoch, fn) {
    if (!this.#run && !this.#open) throw new AwError("tid_carrier_closed");
    if (typeof fn !== "function" || types.isProxy(fn) ||
        deferred(fn))
      throw new AwError("tid_carrier_unsupported_tool");
    const expected = identity(task, sessionId, sessionEpoch);
    let row;
    try {
      row = this.#row(sessionId, expected.instance_id);
    } catch (cause) {
      if (cause.code !== "ENOENT") throw cause;
      throw new AwError("tid_carrier_session_unbound", { cause });
    }
    if (!row?.active || row.pending)
      throw new AwError("tid_carrier_session_unbound");
    for (const [key, value] of Object.entries(expected))
      if (row[key] !== value) throw new AwError("tid_carrier_binding_mismatch");
    this.#run ??= this.#open();
    return eager(this.#run(row.slot, fn));
  }
}

function checkOperation(operation, arity, expected) {
  if (arity !== expected || typeof operation !== "function" ||
      types.isProxy(operation) || types.isGeneratorFunction(operation))
    throw new AwError("tid_carrier_unsupported_tool");
}

/** One writer per event loop. Dispatch again at every native worker entry. */
export class AsyncSessionCarrier {
  #publication;
  #revokeOnClose;

  constructor(publish, { revokeOnClose = false } = {}) {
    this.#revokeOnClose = revokeOnClose;
    if (typeof publish !== "function" || types.isProxy(publish) || deferred(publish))
      throw new AwError("tid_carrier_invalid_writer");
    this.#publication = new AsyncPublication(publish);
  }

  get busy() {
    return this.#publication.busy;
  }

  /** Bind a listener to the active dispatch until its operation settles. */
  bindCallback(callback) {
    checkOperation(callback, arguments.length, 1);
    return this.#publication.bind(callback);
  }

  /** By default close drains accepted calls. Sight bindings revoke on close. */
  bindSession(task, sessionKey) {
    if (arguments.length !== 2) throw new AwError("tid_carrier_binding_mismatch");
    const revoke = this.#revokeOnClose;
    let dispatch = this.#capture(task, sessionKey, () => !revoke || !!dispatch);
    return Object.freeze({
      async run(operation) {
        if (!dispatch) throw new AwError(revoke ? "tid_carrier_session_unacknowledged" : "tid_carrier_closed");
        checkOperation(operation, arguments.length, 1);
        return dispatch(operation);
      },
      close() { dispatch = undefined; },
    });
  }

  async runTool(task, sessionKey, operation) {
    checkOperation(operation, arguments.length, 3);
    return this.#capture(task, sessionKey)(operation);
  }

  #capture(task, sessionKey, active = () => true) {
    const marker = keyIdentity(task, sessionKey);
    const { signal } = task;
    const admitted = captureScope(task, marker.instanceId);
    const live = () => active() && admitted();
    return async operation => {
      try {
        return await this.#publication.run(marker, live, operation);
      } catch (error) {
        if (error?.code === "tid_carrier_session_unacknowledged") signal?.throwIfAborted();
        throw error;
      }
    };
  }
}

/** Publish the dispatch identity on the calling thread for a synchronous tool. */
export class SessionCarrier {
  #sync;

  constructor(publish) {
    this.#sync = new SyncPublication(publish);
  }

  runToolSync(task, sessionId, sessionEpoch, fn) {
    this.#sync.check(fn);
    const { instance_id: instanceId } = identity(task, sessionId, sessionEpoch);
    return this.#sync.run(Object.freeze({ instanceId, sessionId, sessionEpoch }), fn, task);
  }
}

class SyncPublication {
  #publish;
  #current = null;
  #failed = false;

  constructor(publish) {
    if (typeof publish !== "function" || types.isProxy(publish) || deferred(publish))
      throw new AwError("tid_carrier_invalid_writer");
    this.#publish = publish;
  }

  #write(marker) {
    const result = this.#publish(marker);
    if (result !== true) {
      discardPromise(result);
      throw new AwError("tid_carrier_publication_failed");
    }
  }

  check(fn) {
    if (typeof fn !== "function" || types.isProxy(fn) || deferred(fn))
      throw new AwError("tid_carrier_unsupported_tool");
    if (this.#failed) throw new AwError("tid_carrier_publication_failed");
  }

  run(marker, fn, task) {
    const previous = this.#current;
    // Profile worker tokens are single-use and have no local Task object.
    const live = task instanceof Task ? captureScope(task, marker.instanceId) : () => true;
    this.#write(marker);
    this.#current = { marker, live };
    let result;
    try {
      result = fn();
    } finally {
      const marked = this.#current;
      this.#current = previous?.live() ? previous : null;
      try {
        if (marked || this.#current) this.#write(this.#current?.marker ?? null);
      } catch (error) {
        this.#failed = true;
        discardPromise(result);
        throw error;
      }
    }
    return eager(result);
  }
}

function validId(value) {
  return typeof value === "string" && /\P{White_Space}/u.test(value) &&
    !/\p{Cc}/u.test(value) && value.isWellFormed();
}

function validUuid(value) {
  return typeof value === "string" &&
    /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/u.test(value) &&
    value !== "00000000-0000-0000-0000-000000000000";
}

const boundPublish = Symbol("boundPublish");

/** Borrow the sender-verified AgentSight v3 table for this runtime. */
export function createSightSessionWriter(fd, handoff, binding) {
  if (process.arch !== "x64" || process.platform !== "linux")
    throw new AwError("tid_carrier_bpf_architecture");
  if (!Array.isArray(handoff) || handoff.length !== 4 ||
      handoff[0] !== 3 || handoff[1] !== 1024 || handoff[2] !== 64 ||
      handoff[3]?.carrier_abi !== 3)
    throw new AwError("tid_carrier_invalid_abi");
  const { registrationId, awInstanceId } = binding ?? {};
  if (!validUuid(registrationId) ||
      handoff[3].registration_id !== registrationId ||
      !validId(awInstanceId))
    throw new AwError("tid_carrier_binding_mismatch");
  const { sightV3 } = addon();
  if (!sightV3) throw new AwError("tid_carrier_native_unavailable");
  const write = sightV3(fd, binding.testFile === true);
  // Each restore stack can change only its own active mark.
  let owner;
  function update(identity, stack) {
    if (owner !== undefined && owner !== stack)
      throw new AwError("tid_carrier_slot_collision");
    let digest = null;
    if (identity !== null) {
      if (identity?.instanceId !== awInstanceId) throw new AwError("tid_carrier_binding_mismatch");
      const { sessionKey } = identity;
      checkSessionKey(sessionKey);
      digest = createHash("sha256").update("agentsight/session-carrier/v3\0")
        .update(sessionKey, "utf8").digest();
    }
    const result = write(digest);
    if (result === true) owner = identity === null ? undefined : stack;
    return result;
  }
  const publish = (identity) => update(identity, "manual");
  publish[boundPublish] = (identity) => update(identity, "async");
  const sync = new SyncPublication((marker) => update(marker, "sync"));
  publish.runToolSync = function (task, sessionKey, fn) {
    if (arguments.length !== 3) throw new AwError("tid_carrier_unsupported_tool");
    sync.check(fn);
    return sync.run(keyIdentity(task, sessionKey), fn, task);
  };
  publish.close = () => write();
  return publish;
}

/** Receive one map at worker startup, before admitting any tool calls. */
export function connectSightSessionWriterSync({
  socketPath = process.env.AW_SIGHT_CARRIER_SOCKET ?? "/run/agent-sec-core/carrier.sock",
  peerUid, registrationId, instanceKey, awInstanceId, timeoutMs = 1000,
}) {
  if (!validId(socketPath) || !isAbsolute(socketPath) ||
      !Number.isInteger(peerUid) || peerUid < 0 || peerUid >= 0xffffffff ||
      !Number.isInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 60000)
    throw new AwError("tid_carrier_invalid_call");
  const { connectSight } = addon();
  if (!connectSight) throw new AwError("tid_carrier_native_unavailable");
  let writer;
  try {
    connectSight(socketPath, peerUid, timeoutMs, (fd, packet) => {
      let handoff;
      try {
        handoff = parseExactJson(new TextDecoder("utf-8", { fatal: true }).decode(packet));
      } catch {
        throw new AwError("tid_carrier_invalid_handoff");
      }
      const status = handoff?.[3];
      if (!validUuid(status?.instance_key) ||
          (instanceKey !== undefined && status.instance_key !== instanceKey) ||
          (registrationId !== undefined && status.registration_id !== registrationId))
        throw new AwError("tid_carrier_binding_mismatch");
      writer = createSightSessionWriter(fd, handoff, {
        registrationId: status.registration_id, awInstanceId,
      });
      return JSON.stringify({ registration_id: status.registration_id, carrier_abi: 3 });
    });
    return writer;
  } catch (error) {
    writer?.close();
    throw error;
  }
}

/** Open a worker-local Sight writer only for an explicit deployment selection. */
export function openOptionalSightSessionWriterSync(options = {}) {
  const { enabled } = options;
  if (enabled !== undefined && typeof enabled !== "boolean")
    throw new AwError("tid_carrier_invalid_call");
  if (enabled === false) return null;
  const settings = ["peerUid", "socketPath", "registrationId", "instanceKey", "timeoutMs", "fd", "handoff"];
  if (enabled === undefined &&
      !settings.some(key => Object.hasOwn(options, key) && options[key] !== undefined)) {
    const flag = process.env.AW_SIGHT_CARRIER_ENABLED ?? "0";
    if (flag === "0") return null;
    if (flag !== "1") throw new AwError("tid_carrier_invalid_call");
  }
  const {
    task, fd, handoff, socketPath, timeoutMs,
    registrationId = process.env.AW_SIGHT_CARRIER_REGISTRATION_ID,
    instanceKey = process.env.AW_SIGHT_CARRIER_INSTANCE_KEY,
    awInstanceId = process.env.AW_SIGHT_CARRIER_AW_INSTANCE_ID,
  } = options;
  const admitted = task === undefined ? undefined : taskBinding(task).instance_id;
  const instance = awInstanceId === undefined ? admitted : awInstanceId;
  if (!validId(instance) || (task !== undefined && admitted !== instance) ||
      (registrationId !== undefined && !validUuid(registrationId)) ||
      (instanceKey !== undefined && !validUuid(instanceKey)))
    throw new AwError("tid_carrier_binding_mismatch");

  let writer;
  if (fd !== undefined || handoff !== undefined) {
    if (fd === undefined || handoff === undefined || registrationId === undefined ||
        socketPath !== undefined || options.peerUid !== undefined || timeoutMs !== undefined)
      throw new AwError("tid_carrier_invalid_call");
    if (!validUuid(handoff?.[3]?.instance_key) ||
        (instanceKey !== undefined && handoff[3].instance_key !== instanceKey))
      throw new AwError("tid_carrier_binding_mismatch");
    writer = createSightSessionWriter(fd, handoff, { registrationId, awInstanceId: instance });
  } else {
    let { peerUid } = options;
    if (peerUid === undefined) {
      const value = process.env.AW_SIGHT_CARRIER_PEER_UID;
      if (!/^[0-9]{1,10}$/.test(value)) throw new AwError("tid_carrier_invalid_call");
      peerUid = Number(value);
    }
    writer = connectSightSessionWriterSync({
      socketPath, timeoutMs, peerUid, registrationId, instanceKey, awInstanceId: instance,
    });
  }
  const carrier = new AsyncSessionCarrier(writer[boundPublish], { revokeOnClose: true });
  const close = writer.close;
  writer.close = () => {
    if (carrier.busy) throw new AwError("tid_carrier_busy");
    close();
  };
  writer.bindSession = function (task, key) {
    if (arguments.length !== 2) throw new AwError("tid_carrier_binding_mismatch");
    if (taskBinding(task).instance_id !== instance) throw new AwError("tid_carrier_binding_mismatch");
    return carrier.bindSession(task, key);
  };
  writer.bindCallback = carrier.bindCallback.bind(carrier);
  return writer;
}
