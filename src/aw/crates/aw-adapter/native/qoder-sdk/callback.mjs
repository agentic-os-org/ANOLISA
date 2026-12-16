/** Bounded callback subprocess with event-specific effect validation. */
import { spawn } from "node:child_process";
async function execute(config, args, payload, signal, timeout) {
  const input = Buffer.from(JSON.stringify(payload));
  if (input.length > 1024 * 1024) throw new Error("native_input_limit");
  if (signal?.aborted) throw new Error("callback_aborted");
  return await new Promise((resolve, reject) => {
    const child = spawn(
      config.executable,
      args,
      { stdio: ["pipe", "pipe", "pipe"], detached: true },
    );
    let failure;
    let stdout = Buffer.alloc(0);
    let stderr = Buffer.alloc(0);
    const stop = (error) => {
      failure ??= error;
      if (child.pid) {
        try {
          process.kill(-child.pid, "SIGKILL");
        } catch (error) {
          if (error.code !== "ESRCH") failure = error;
        }
      }
    };
    const abort = () => stop(new Error("callback_aborted"));
    const timer = setTimeout(
      () => stop(new Error("callback_timeout")),
      timeout,
    );
    signal?.addEventListener("abort", abort, { once: true });
    child.on("error", stop);
    child.stdin.on("error", stop);
    child.stdout.on("data", (data) => {
      if (stdout.length + data.length > 1024 * 1024)
        stop(new Error("callback_stdout_limit"));
      else stdout = Buffer.concat([stdout, data]);
    });
    child.stderr.on("data", (data) => {
      if (stderr.length + data.length > 65536)
        stop(new Error("callback_stderr_limit"));
      else stderr = Buffer.concat([stderr, data]);
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
      if (stderr.length) process.stderr.write(stderr);
      if (failure) return reject(failure);
      resolve({ code, stdout });
    });
    child.stdin.end(input);
    if (signal?.aborted) abort();
  });
}

export async function lifecycle(config, phase, key = "") {
  const { code } = await execute(config,
    ["bridge", "--adapter", "qoder-sdk", "--binding", config.binding],
    { phase, key, pid: process.pid }, undefined, 5000);
  if (code !== 0) throw new Error(`lifecycle_${phase}_exit_${code}`);
}

/** Include CLI invocation grace (2s), cleanup (2s), and process/reply headroom (1s). */
export function callbackTimeoutMs(hook) { return hook.budget_ms + 5000; }

export async function invoke(config, hook, payload, signal) {
  // Worker clipping can split a surrogate pair. Keep the UTF-16 length and send valid Unicode to AW.
  if (payload.hook_event_name === "PostToolUseFailure" && payload.tool_name === "Bash" &&
      typeof payload.error === "string") payload.error = payload.error.toWellFormed();
  const { code, stdout } = config.scope ? await config.scope.invoke(hook, payload, signal) : await execute(config,
    ["hook", "--adapter", "qoder-sdk", "--binding", config.binding,
      "--event", hook.event, "--step", hook.step, "--on-error", hook.on_error],
    payload, signal, callbackTimeoutMs(hook));
  if (code === 2 && hook.event === "input.submit") {
    const reason = stdout.length ? JSON.parse(stdout.toString("utf8")) : "Input blocked by AW policy";
    if (typeof reason !== "string") throw new Error("invalid_native_response");
    return { decision: "block", reason };
  }
  if (code === 2 && hook.event === "tool.before") {
    const reason = stdout.length ? JSON.parse(stdout.toString("utf8")) : "Tool blocked by AW policy";
    if (typeof reason !== "string") throw new Error("invalid_native_response");
    return { hookSpecificOutput: { hookEventName: "PreToolUse",
      permissionDecision: "deny", permissionDecisionReason: reason } };
  }
  if (code !== 0) throw new Error(`callback_exit_${code}`);
  const value = stdout.length ? JSON.parse(stdout.toString("utf8")) : {};
  if (hook.event === "tool.before" && payload.hook_event_name === "PreToolUse" &&
      value && Object.keys(value).length === 1 &&
      Object.keys(value.hookSpecificOutput ?? {}).length === 2 &&
      value.hookSpecificOutput.hookEventName === "PreToolUse" &&
      value.hookSpecificOutput.updatedInput && typeof value.hookSpecificOutput.updatedInput === "object" &&
      !Array.isArray(value.hookSpecificOutput.updatedInput)) return value;
  if (hook.event === "tool.after" && hook.replace_result && value) {
    if (payload.hook_event_name === "PostToolUse" &&
        Object.keys(value).length === 1 && Object.keys(value.hookSpecificOutput ?? {}).length === 2 &&
        value.hookSpecificOutput.hookEventName === "PostToolUse" &&
        typeof value.hookSpecificOutput.updatedToolOutput === "string") return value;
    if (payload.hook_event_name === "PostToolUseFailure" && payload.tool_name === "Bash" &&
        Object.keys(value).length === 2 && value.decision === "block" &&
        typeof value.reason === "string" && value.reason.length) return value;
  }
  if (!value || Array.isArray(value) || typeof value !== "object" || Object.keys(value).length)
    throw new Error("unsupported_qoder_sdk_directive");
  return value;
}

export function verifyHookEnvironment(env = {}) {
  if (process.env.QODERCLI_PATH || env.QODERCLI_PATH)
    throw new Error("QODERCLI_PATH overrides the bundled Qoder SDK runtime");
  for (const environment of [process.env, env])
    if (/^(1|true|yes|on)$/i.test((environment.QODER_HEADLESS_FAST_HOOKS ?? "").trim()))
      throw new Error("QODER_HEADLESS_FAST_HOOKS disables native hooks");
}

export function verifyHookSettings(effective) {
  if (!effective || typeof effective !== "object" || Array.isArray(effective) ||
      effective.disableAllHooks === true || effective.hooksConfig?.enabled === false ||
      effective.hooksConfig?.headlessFastMode === true)
    throw new Error("AW requires native Hooks enabled for the Query lifetime");
}
