/** Attribute a trusted, synchronous Linux tool operation to its AW session. */
import { closeSync, constants, fstatSync, openSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { isAbsolute } from "node:path";
import { types } from "node:util";
import { AwError, Task } from "./client.mjs";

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

function identity(task, sessionId, sessionEpoch) {
  if (!(task instanceof Task) || !task._activeScope())
    throw new AwError("tid_carrier_session_unacknowledged");
  task.signal?.throwIfAborted();
  const expected = {
    cwd: task.cwd,
    adapter: task.instance.options.capabilities.adapter,
    binding_id: task.instance.options.target,
    instance_id: task.connection.handle.binding.instance_id,
    session_epoch: sessionEpoch,
  };
  if ([sessionId, ...Object.values(expected)].some((v) => typeof v !== "string" || !v.trim()))
    throw new AwError("tid_carrier_binding_mismatch");
  return expected;
}

export class TidCarrier {
  #run;
  #registry;

  static fromBpfPin(pin, registryPath) {
    return new TidCarrier(pin, registryPath, true);
  }

  /** File-backed ABI fixture. Does not provide kernel enforcement. */
  static fromMmapFile(file, registryPath) {
    return new TidCarrier(file, registryPath, false);
  }

  constructor(path, registryPath, pinned) {
    if (!isAbsolute(path) || !isAbsolute(registryPath))
      throw new AwError("tid_carrier_path_must_be_absolute");
    this.#registry = registryPath;
    let native;
    try {
      native = createRequire(import.meta.url)("./tid-carrier.node");
    } catch (cause) {
      throw new AwError("tid_carrier_native_unavailable", {
        message: "Compile the optional tid-carrier.c addon beside tid-carrier.mjs",
        cause,
      });
    }
    this.#run = (slot, fn) => native(path, pinned, slot, fn);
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
    if (typeof fn !== "function" || types.isProxy(fn) ||
        types.isAsyncFunction(fn) || types.isGeneratorFunction(fn) ||
        Object.prototype.toString.call(fn) !== "[object Function]")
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
    return this.#run(row.slot, () => {
      const result = fn();
      if (typeof result?.then === "function" || typeof result?.next === "function" ||
          typeof result?.[Symbol.asyncIterator] === "function")
        throw new AwError("tid_carrier_unsupported_tool");
      return result;
    });
  }
}
