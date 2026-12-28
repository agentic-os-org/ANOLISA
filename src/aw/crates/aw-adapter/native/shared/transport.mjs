/** One bounded CLI child; completion joins owned stdio and cancellation kills its group. */
import { spawn } from "node:child_process";
import { closeSync, constants, fstatSync, openSync, readFileSync, writeSync } from "node:fs";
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

// Raised only before spawning a child. Callers can prove no request was sent.
export class NativeInputLimit extends Error {}

export async function run(executable, args, input, timeout, signal, environment) {
  if (input.length > 1024 * 1024) throw new NativeInputLimit("native_input_limit");
  if (signal?.aborted) throw new Error("callback_aborted");
  return await new Promise((resolve, reject) => {
    const child = spawn(executable, args, {
      stdio: ["pipe", "pipe", "pipe"], detached: true, env: environment,
    });
    let failure;
    let stdout = Buffer.alloc(0);
    let stderr = Buffer.alloc(0);
    const stop = (error) => {
      failure ??= error;
      if (child.pid) {
        try { process.kill(-child.pid, "SIGKILL"); }
        catch (error) { if (error.code !== "ESRCH") failure = error; }
      }
    };
    const abort = () => stop(new Error("callback_aborted"));
    const timer = setTimeout(() => stop(new Error("callback_timeout")), timeout);
    signal?.addEventListener("abort", abort, { once: true });
    child.on("error", stop);
    child.stdin.on("error", stop);
    child.stdout.on("data", (data) => {
      if (stdout.length + data.length > 1024 * 1024) stop(new Error("callback_stdout_limit"));
      else stdout = Buffer.concat([stdout, data]);
    });
    child.stderr.on("data", (data) => {
      if (stderr.length + data.length > 65536) stop(new Error("callback_stderr_limit"));
      else stderr = Buffer.concat([stderr, data]);
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
      if (stderr.length) diagnostics.write(stderr);
      if (failure) reject(failure);
      else resolve({ code, stdout });
    });
    child.stdin.end(input);
  });
}
