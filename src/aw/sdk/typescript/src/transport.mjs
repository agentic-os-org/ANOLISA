/** Bounded Linux Unix-socket transport. Each request is sent once. */
import net from "node:net";
import { closeSync, constants, fstatSync, openSync, readFileSync, writeSync } from "node:fs";
import { lstat } from "node:fs/promises";
import { dirname, isAbsolute } from "node:path";
import { isMainThread } from "node:worker_threads";

/** A diagnostic must never queue work or emit an error on the host stream. */
export const diagnostics = {
  write(message) {
    // A Worker's private stderr can be redirected independently of fd 2.
    if (!isMainThread) return;
    try {
      const sink = fstatSync(2);
      if (sink.isFile()) return writeSync(2, message);
      if (sink.isSocket()) {
        // A socket cannot be reopened with independent nonblocking flags.
        const info = readFileSync("/proc/self/fdinfo/2", "utf8");
        const flags = Number.parseInt(/^flags:\s+([0-7]+)/m.exec(info)?.[1], 8);
        if (flags & constants.O_NONBLOCK) writeSync(2, message);
        return;
      }
      // Reopen pipes independently. A dup would share the host's status flags.
      const fd = openSync(
        "/proc/self/fd/2",
        constants.O_WRONLY | constants.O_NONBLOCK | constants.O_NOCTTY,
      );
      try {
        writeSync(fd, message);
      } finally {
        closeSync(fd);
      }
    } catch {
      // Full, closed and unsupported sinks can drop this diagnostic.
    }
  },
};

export const SERVICE = "aw-service/v1alpha7";
export const SDK = "aw-sdk/v1";
const MAX_FRAME = 9 * 1024 * 1024;
const unavailable = new Set([
  "ENOENT",
  "ECONNREFUSED",
  "ECONNRESET",
  "EPIPE",
  "ETIMEDOUT",
]);
export class AwError extends Error {
  constructor(code, { transport = false, requestSent = false, cause, message } = {}) {
    super(message ?? code, { cause });
    this.name = "AwError";
    this.code = code;
    this.unavailable = transport && unavailable.has(code);
    this.requestSent = Boolean(requestSent);
  }
}
export function parseExactJson(text) {
  return JSON.parse(text, (_key, value, ctx) =>
    typeof value === "number" &&
    ctx?.source &&
    JSON.stringify(value) !== ctx.source
      ? JSON.rawJSON(ctx.source)
      : value,
  );
}

export function sameIdentity(a, b) {
  return (
    a &&
    b &&
    a.generation === b.generation &&
    a.config_revision === b.config_revision
  );
}

export function callbackResult(result) {
  const bytes = (value) =>
    Array.isArray(value) &&
    value.length <= 1024 * 1024 &&
    value.every((byte) => Number.isInteger(byte) && byte >= 0 && byte <= 255);
  if (
    !result || ![0, 2].includes(result.code) ||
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

export async function rpc(endpoint, identity, operation, timeoutMs, signal, attempt) {
  if (!Number.isInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 60000)
    throw new AwError("invalid_timeout");
  if (!isAbsolute(endpoint)) throw new AwError("endpoint_must_be_absolute");
  signal?.throwIfAborted();
  const expires = process.hrtime.bigint() + BigInt(timeoutMs) * 1000000n;
  try {
    const parent = await lstat(dirname(endpoint));
    const socket = await lstat(endpoint);
    if (
      !parent.isDirectory() ||
      parent.uid !== process.geteuid() ||
      parent.mode & 0o077 ||
      !socket.isSocket() ||
      socket.uid !== process.geteuid() ||
      socket.mode & 0o077
    )
      throw new AwError("endpoint_identity");
  } catch (error) {
    if (error instanceof AwError) throw error;
    throw new AwError(error.code, { transport: true, cause: error });
  }
  signal?.throwIfAborted();
  // Encode the monotonic integer exactly, including after 104 days of host uptime.
  const payload = Buffer.from(
    `{"api_version":${JSON.stringify(SERVICE)},"identity":${JSON.stringify(identity ?? null)},"deadline_ns":${expires},"operation":${JSON.stringify(operation)}}`,
  );
  if (payload.length > MAX_FRAME) throw new AwError("frame_limit");
  const prefix = Buffer.alloc(4);
  prefix.writeUInt32BE(payload.length);
  return await new Promise((resolve, reject) => {
    const socket = net.createConnection({ path: endpoint });
    let data = Buffer.alloc(0),
      size,
      reply,
      requestSent = false,
      settled = false;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (attempt) attempt.ref = undefined;
      signal?.removeEventListener("abort", abort);
      socket.destroy();
      if (error) reject(error);
      else resolve(value);
    };
    // A complete validated frame stays authoritative if socket teardown stalls.
    const close = (error) => {
      if (reply) finish(reply.error, reply.value);
      else finish(error);
    };
    const abort = () =>
      close(signal.reason ?? new DOMException("Cancelled", "AbortError"));
    const left = Number((expires - process.hrtime.bigint()) / 1000000n);
    const timer = setTimeout(
      () => close(new AwError("ETIMEDOUT", { transport: true, requestSent })),
      Math.max(0, left),
    );
    if (attempt?.background) {
      socket.unref();
      timer.unref();
      attempt.ref = () => {
        socket.ref();
        timer.ref();
      };
    }
    signal?.addEventListener("abort", abort, { once: true });
    socket.on("connect", () => {
      if (signal?.aborted) return abort();
      requestSent = true;
      socket.write(Buffer.concat([prefix, payload]));
    });
    socket.on("error", (error) =>
      close(new AwError(error.code, { transport: true, requestSent, cause: error })),
    );
    socket.on("end", () =>
      close(new AwError("ECONNRESET", { transport: true, requestSent })),
    );
    socket.on("data", (chunk) => {
      if (settled) return;
      if (process.hrtime.bigint() >= expires)
        return finish(new AwError("ETIMEDOUT", { transport: true, requestSent }));
      if (data.length + chunk.length > MAX_FRAME + 4)
        return finish(new AwError("frame_limit"));
      data = Buffer.concat([data, chunk]);
      if (data.length >= 4 && size === undefined) {
        size = data.readUInt32BE(0);
        if (size > MAX_FRAME || size === 0)
          return finish(new AwError("frame_limit"));
      }
      if (size === undefined || data.length < size + 4) return;
      try {
        if (data.length !== size + 4) throw new AwError("invalid_frame");
        // Keep a leading BOM visible so JSON.parse rejects it.
        const text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(
          data.subarray(4),
        );
        const response = JSON.parse(text);
        if (response.api_version !== SERVICE)
          throw new AwError("protocol_version");
        if (
          !response.identity?.generation ||
          !response.identity?.config_revision
        )
          throw new AwError("invalid_response");
        if (identity && !sameIdentity(identity, response.identity)) {
          if (["release_instance", "approval_next"].includes(operation.method) || operation.close === true)
            throw new AwError("stale_service");
          throw new AwError("ECONNRESET", { transport: true, requestSent });
        }
        if (response.error !== null) {
          if (typeof response.error !== "string" || response.result !== null)
            throw new AwError("invalid_response");
          reply = { error: new AwError(response.error) };
        } else {
          if (!response.result || typeof response.result !== "object")
            throw new AwError("invalid_response");
          // Older peers only include the structured replacement. Recover its
          // tokens from the frame before exposing a JavaScript number projection.
          if (response.result.directive?.type === "replace_input" &&
              response.result.replacement_json === undefined) {
            response.result.replacement_json = JSON.stringify(parseExactJson(text).result.directive.input);
          }
          reply = { value: response };
        }
        // Each AW connection carries one reply. Let the peer retire its slot
        // before the caller submits another operation on a fresh connection.
        socket.end();
      } catch (error) {
        finish(
          error instanceof AwError
            ? error
            : new AwError("invalid_response", { cause: error }),
        );
      }
    });
    if (signal?.aborted) abort();
  });
}
