import assert from "node:assert/strict";
import { mkdtemp, mkdir, writeFile, rm } from "node:fs/promises";
import { binary, configuration as makeConfiguration, serviceFixture, writeDescriptor } from "../../../typescript/tests/service-fixture.mjs";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";
import { createQoderBridge } from "../src/index.mjs";

const execute = promisify(execFile);
export { setTimeout as delay } from "node:timers/promises";
export const before = {
  hook_event_name: "PreToolUse",
  session_id: "session",
  tool_use_id: "call",
  tool_name: "Bash",
  tool_input: { command: "true" },
};
export const rawResult = "SYNTHETIC_RAW_SECRET";
export const reviewedResult = "REVIEWED_SAFE_BODY";
export const replacementOutput = {
  hookSpecificOutput: { hookEventName: "PostToolUse", updatedToolOutput: reviewedResult },
};

export async function fixture(required = true, input = false) {
  const root = await mkdtemp("/tmp/aw-sdk-bridge-");
  await mkdir(root + "/state", { mode: 0o700 });
  await mkdir(root + "/work");
  const check = (id) => ({
    enabled: true,
    required,
    steps: [{ id, provider: "policy", operation: "check", effects: ["observe", "block"], on_error: "block" }],
  });
  const events = { "tool.before": check("before") };
  if (input) events["input.submit"] = check("input");
  const state = root + "/state";
  const configuration = makeConfiguration("bridge", events, {
    state,
    providers: {
      policy: {
        protocol: "aw-provider/v1alpha2",
        config: { deny_file: root + "/deny" },
        transport: {
          type: "stdio",
          location: "agent",
          argv: [
            "/usr/bin/python3",
            fileURLToPath(
              new URL("../../../tests/fixtures/sdk-deny.py", import.meta.url),
            ),
          ],
        },
        timeout_ms: 1000,
        max_output_bytes: 4096,
      },
    },
  });
  const configFile = root + "/aw.json";
  await writeFile(configFile, JSON.stringify(configuration), { mode: 0o600 });
  let bridge;
  const { endpoint, start, stop: stopService } = serviceFixture(configFile, state);
  const calls = [],
    options = [],
    postOutputs = [];
  const nativeQuery = (input) => {
    options.push(input.options);
    return {
      closed: false,
      async close() {
        this.closed = true;
      },
      async interrupt() {
        calls.push("interrupt");
      },
      async initializationResult() {
        return "native-ready";
      },
      async *[Symbol.asyncIterator]() {
        for (const group of input.options.hooks.SessionStart ?? []) {
          for (const callback of group.hooks) {
            await callback({
              hook_event_name: "SessionStart",
              session_id: "session",
              source: "startup",
              cwd: input.options.cwd ?? root + "/work",
            });
          }
        }
        if (input.options.hooks.UserPromptSubmit) {
          calls.push("input");
          for (const group of input.options.hooks.UserPromptSubmit) {
            const result = await group.hooks[0]({
              hook_event_name: "UserPromptSubmit",
              session_id: "session",
              cwd: input.options.cwd ?? root + "/work",
              prompt: input.prompt,
            });
            if (result.decision === "block") {
              calls.push("input-denied");
              return;
            }
          }
        }
        calls.push("model");
        yield { type: "model" };
        if (input.prompt === "text") return;
        const payload = { ...before, cwd: input.options.cwd ?? root + "/work" };
        for (const group of input.options.hooks.PreToolUse) {
          const result = await group.hooks[0](payload, "call");
          if (result.hookSpecificOutput?.permissionDecision === "deny") {
            calls.push("denied");
            return;
          }
        }
        calls.push("tool");
        const failed = ["failure", "sensitive-failure", "bash-exit"].includes(input.prompt);
        const error = input.prompt === "bash-exit" ? `Exit code 7\n${rawResult}` : rawResult;
        const postName = failed ? "PostToolUseFailure" : "PostToolUse";
        const post = {
          ...payload,
          hook_event_name: postName,
          ...(failed
            ? { error: input.prompt === "failure" ? "tool error" : error, is_interrupt: false }
            : { tool_response: input.prompt === "sensitive" ? rawResult : "ok" }),
        };
        for (const group of input.options.hooks[postName]) {
          for (const callback of group.hooks) {
            const result = await callback(post, "call");
            postOutputs.push(result);
            if (result.continue === false) return;
          }
        }
        yield { type: "result" };
      },
    };
  };
  return {
    root,
    configFile,
    configuration,
    calls,
    options,
    postOutputs,
    stopService,
    async configureReplacement() {
      const spec = configuration.spec;
      // Keep both phases within one Provider discovery on busy test runners.
      const policy = spec.providers.policy;
      policy.config.record_file = root + "/post.log";
      policy.config.fail_file = root + "/fail";
      policy.transport.argv = [
        "/usr/bin/python3", "-S",
        fileURLToPath(new URL("../../../tests/fixtures/sdk-replace.py", import.meta.url)),
      ];
      spec.events["tool.after"] = {
        enabled: true,
        required,
        steps: [
          { id: "observe", provider: "policy", operation: "record", effects: ["observe"], on_error: "report" },
          { id: "replace", provider: "policy", operation: "scan", effects: ["observe", "replace_result"], on_error: "report" },
        ],
      };
      await writeFile(configFile, JSON.stringify(configuration));
    },
    async bridge(extra = {}) {
      bridge = await createQoderBridge({
        configFile,
        executable: binary,
        query: nativeQuery,
        availability: required ? "required" : "native_fallback",
        cwd: root + "/work",
        attachTimeoutMs: 300,
        ...extra,
      });
      return bridge;
    },
    descriptor() {
      return writeDescriptor({ configFile, descriptorFile: root + "/descriptor.json" }, "qoder-public-hooks");
    },
    async attach() {
      await start();
      const response = await execute(
        binary,
        [
          "connect",
          "--socket",
          endpoint,
          "--sdk-pid",
          String(process.pid),
          "--timeout-ms",
          "5000",
        ],
        { timeout: 8000 },
      );
      assert.equal(JSON.parse(response.stdout).result.state, "completed");
    },
    async close() {
      try {
        await bridge?.close();
      } finally {
        await stopService();
        await rm(root, { recursive: true, force: true });
      }
    },
  };
}
