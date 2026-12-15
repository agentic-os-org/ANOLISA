/**
 * register() lifecycle around a configuration the plugin refuses.
 *
 * A hot-reload can call register() again without the host firing
 * gateway_stop for the previous instance, so the plugin tears the stale
 * client down itself (see the `activeClient` note in src/index.ts). That
 * teardown has to run *before* `resolveConfig`, not after it: a config
 * error — the `profile: "expert"` rejection in particular — aborts
 * register(), the host keeps nothing from the failed registration, and the
 * stale subprocess would outlive the plugin that owned it, holding the
 * sqlite/git locks until the gateway exits. The reload that fixes the
 * config would then start a second child behind those locks.
 *
 * Nothing here spawns a subprocess: `McpStdioClient` starts lazily on the
 * first tool call and `stop()` on an unstarted client returns immediately,
 * so these tests drive the real register() against a mock host API and
 * observe the teardown through a `stop()` spy.
 */

import { describe, it, before, after } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { McpStdioClient } from "../../src/mcp-client.js";

const plugin = (await import("../../src/index.js")).default;

// resolveConfig requires an existing, executable binaryPath. It is never
// spawned — capture tests replace callTool before it can start a process.
const binDir = fs.mkdtempSync(path.join(os.tmpdir(), "agent-memory-register-"));
const binaryPath = path.join(binDir, "agent-memory");
fs.writeFileSync(binaryPath, "#!/bin/sh\nexit 0\n");
fs.chmodSync(binaryPath, 0o755);

/** Valid config; `sessionId` doubles as the identity of the client that
 *  carried it, which is how the assertions below tell the stale client
 *  apart from the one a later register() creates. */
function config(sessionId: string, extra: Record<string, unknown> = {}) {
  return { binaryPath, userId: "1000", sessionId, profile: "advanced", ...extra };
}

type MockHost = ReturnType<typeof mockApi>;
type Cleanup = () => Promise<void>;
type Hook = (event?: unknown, ctx?: Record<string, unknown>) => Promise<unknown>;

function mockApi(
  pluginConfig: Record<string, unknown>,
  lifecycle?: { onDispose?: (cleanup: Cleanup) => () => void },
) {
  const tools: string[] = [];
  const hooks: string[] = [];
  const handlers = new Map<string, Hook>();
  const warnings: string[] = [];
  const api = {
    pluginConfig,
    lifecycle,
    resolvePath: (p: string) => p,
    logger: {
      info: () => {},
      debug: () => {},
      error: () => {},
      warn: (message: string) => {
        warnings.push(message);
      },
    },
    on: (event: string, handler: Hook) => {
      assert.ok(!handlers.has(event), `unexpected duplicate hook: ${event}`);
      hooks.push(event);
      handlers.set(event, handler);
    },
    registerTool: (spec: { name: string }) => {
      tools.push(spec.name);
    },
    registerMemoryCapability: () => {},
    registerMemoryCorpusSupplement: () => {},
  };
  return { api: api as never, tools, hooks, handlers, warnings };
}

function register(host: MockHost) {
  plugin.register(host.api);
  return host;
}

/** The sessionId of the config a stopped client was built from. */
function sessionIdOf(client: McpStdioClient): string | undefined {
  return (client as unknown as { config?: { sessionId?: string } }).config?.sessionId;
}

// `activeClient` is module-scoped, so the registrations below are one
// continuous sequence: each test asserts on the stops it added, not on an
// absolute count.
const stopped: McpStdioClient[] = [];
const realStop = McpStdioClient.prototype.stop;

before(() => {
  McpStdioClient.prototype.stop = async function (this: McpStdioClient) {
    stopped.push(this);
    return realStop.call(this);
  };
});

after(() => {
  McpStdioClient.prototype.stop = realStop;
  fs.rmSync(binDir, { recursive: true, force: true });
});

describe("register() stale-client teardown", () => {
  it("registers the memory contract and leaves nothing to tear down on first load", () => {
    const host = register(mockApi(config("ses_first")));

    assert.deepEqual(
      [...host.tools].sort(),
      [
        "anolisa_memory_get",
        "anolisa_memory_search",
        "memory_get_context",
        "memory_observe",
      ].sort(),
    );
    assert.deepEqual(host.hooks, ["before_prompt_build", "gateway_stop", "agent_end"]);
    assert.deepEqual(stopped, []);
  });

  it("still stops the stale client when the reload's profile is rejected", () => {
    const reloaded = register(mockApi(config("ses_stale")));
    assert.deepEqual(
      stopped.map(sessionIdOf),
      ["ses_first"],
      "the successful reload tears down the client it replaced",
    );
    assert.match(
      reloaded.warnings.join("\n"),
      /previous client still active during register\(\)/,
    );

    const mark = stopped.length;
    const failed = mockApi(config("ses_rejected", { profile: "expert" }));

    assert.throws(
      () => plugin.register(failed.api),
      /profile 'expert' cannot run the OpenClaw adapter/,
    );

    // The point of the ordering: register() aborted, and the subprocess the
    // previous registration owned was stopped on the way out rather than
    // stranded with no hook left that could ever reach it.
    assert.deepEqual(
      stopped.slice(mark).map(sessionIdOf),
      ["ses_stale"],
      "a rejected reload must still stop the client it was replacing",
    );
    assert.deepEqual(failed.tools, [], "a rejected register() registers no tools");
    assert.deepEqual(failed.hooks, [], "a rejected register() registers no hooks");
  });

  it("does not tear the same stale client down a second time", () => {
    const mark = stopped.length;
    const recovered = register(mockApi(config("ses_recovered")));

    assert.deepEqual(
      stopped.slice(mark),
      [],
      "the client stopped by the failed reload is already gone; only a live one may be stopped",
    );
    assert.ok(
      !recovered.warnings.some((w) => /previous client still active/.test(w)),
      `unexpected teardown warning: ${recovered.warnings.join(" | ")}`,
    );
    assert.deepEqual(recovered.tools.length, 4);
  });

  it("keeps tearing the stale client down across a successful reload", () => {
    const mark = stopped.length;
    register(mockApi(config("ses_again")));

    assert.deepEqual(stopped.slice(mark).map(sessionIdOf), ["ses_recovered"]);
  });
});

describe("plugin shutdown ownership", () => {
  for (const mode of ["disposal", "legacy", "partial lifecycle"] as const) {
    it(`awaits subprocess shutdown using ${mode}`, async () => {
      const disposers: Cleanup[] = [];
      const lifecycle =
        mode === "legacy"
          ? undefined
          : mode === "partial lifecycle"
            ? {}
            : {
                onDispose: (cleanup: Cleanup) => {
                  disposers.push(cleanup);
                  return () => {};
                },
              };
      const host = register(mockApi(config("ses_shutdown"), lifecycle));
      const hasDisposal = mode === "disposal";
      assert.equal(disposers.length, hasDisposal ? 1 : 0);
      assert.equal(host.handlers.has("gateway_stop"), !hasDisposal);
      const cleanup = hasDisposal
        ? disposers[0]
        : host.handlers.get("gateway_stop")!;

      const spyStop = McpStdioClient.prototype.stop;
      let release!: () => void;
      const gate = new Promise<void>((resolve) => {
        release = resolve;
      });
      let calls = 0;
      McpStdioClient.prototype.stop = async () => {
        calls++;
        await gate;
      };
      let completed = false;
      const pending = cleanup().then(() => {
        completed = true;
      });
      try {
        await Promise.resolve();
        assert.equal(calls, 1);
        assert.equal(
          completed,
          false,
          "the host must wait for the child to exit",
        );
      } finally {
        release();
        await pending;
        McpStdioClient.prototype.stop = spyStop;
      }

      // After a reload disposes the old instance, shutdown can still dispatch
      // hooks from its old registry. It must have no gateway_stop to re-enter.
      if (hasDisposal) {
        await host.handlers.get("gateway_stop")?.();
        assert.equal(calls, 1);
      }
      const mark = stopped.length;
      const replacement = register(mockApi(config("ses_after_shutdown")));
      assert.equal(
        stopped.length,
        mark,
        "cleanup must release the active client",
      );
      assert.deepEqual(replacement.warnings, []);
      await replacement.handlers.get("gateway_stop")!();
    });
  }

  it("reports disposal errors and releases the failed client", async () => {
    const disposers: Cleanup[] = [];
    const host = register(
      mockApi(config("ses_failed_shutdown"), {
        onDispose: (cleanup: Cleanup) => {
          disposers.push(cleanup);
          return () => {};
        },
      }),
    );
    assert.equal(disposers.length, 1);
    const spyStop = McpStdioClient.prototype.stop;
    McpStdioClient.prototype.stop = async () => {
      throw new Error("shutdown failed");
    };
    try {
      await disposers[0]();
    } finally {
      McpStdioClient.prototype.stop = spyStop;
    }
    assert.ok(
      host.warnings.some((warning) =>
        /cleanup error \(shutdown failed\)/.test(warning),
      ),
    );
    const mark = stopped.length;
    const replacement = register(mockApi(config("ses_after_failure")));
    assert.equal(stopped.length, mark);
    assert.deepEqual(replacement.warnings, []);
    await replacement.handlers.get("gateway_stop")!();
  });
});

describe("auto-capture persistence", () => {
  const user = { role: "user", content: "Check the deployment." };
  const answer = { role: "assistant", content: "I found that the deployment uses SQLite." };
  for (const [scenario, event] of [
    ["a failed run", { success: false, messages: [user, answer] }],
    ["an unanswered prompt", { success: true, messages: [answer, user] }],
    ["a provider error", { success: true, messages: [user, { ...answer, stopReason: "error" }] }],
    ["an aborted reply", { success: true, messages: [user, { ...answer, stopReason: "aborted" }] }],
  ] as const) {
    it(`skips ${scenario} without suppressing a later success`, async (context) => {
      const host = register(mockApi(config("ses_capture_turn")));
      context.after(async () => { await host.handlers.get("gateway_stop")!(); });
      const writes: Array<{ name: string; content: unknown }> = [];
      const write = async (name: string, args: Record<string, unknown>) => {
        writes.push({ name, content: args.content });
        return "observed at fixture.md";
      };
      context.mock.method(McpStdioClient.prototype, "callTool", write);
      const capture = host.handlers.get("agent_end")!;
      await capture(event, {});
      assert.deepEqual(writes, []);

      const completed = { success: true, messages: [user, answer] };
      await capture(completed, {});
      await capture(completed, {});
      assert.deepEqual(writes, [{ name: "memory_capture", content: answer.content }]);
    });
  }

  for (const rejectFirst of [false, true]) {
    it(`deduplicates pending captures when the first write ${rejectFirst ? "fails" : "succeeds"}`, async () => {
      const host = register(mockApi(config("ses_capture_pending")));
      const realCall = McpStdioClient.prototype.callTool;
      let release!: () => void;
      const gate = new Promise<void>((resolve) => { release = resolve; });
      let calls = 0;
      McpStdioClient.prototype.callTool = async () => {
        calls++;
        if (calls === 1) {
          await gate;
          if (rejectFirst) throw new Error("temporary storage failure");
        }
        return "observed at fixture.md";
      };
      const event = {
        messages: [{ role: "assistant", content: "I found that the project uses SQLite." }],
      };
      try {
        const capture = host.handlers.get("agent_end")!;
        const first = capture(event, {});
        const overlapping = capture(event, {});
        try {
          assert.equal(calls, 1, "an identical in-flight capture must be suppressed");
        } finally {
          release();
          await Promise.all([first, overlapping]);
        }
        await capture(event, {});
        assert.equal(calls, rejectFirst ? 2 : 1, "only a failed capture is retried");
        await capture(event, {});
        assert.equal(calls, rejectFirst ? 2 : 1, "a saved capture remains deduplicated");
      } finally {
        release();
        McpStdioClient.prototype.callTool = realCall;
        await host.handlers.get("gateway_stop")!();
      }
    });
  }

  it("retries a failed observation and deduplicates only after it is saved", async () => {
    const host = register(mockApi(config("ses_capture_retry")));
    const realCall = McpStdioClient.prototype.callTool;
    const attempts: Array<{ name: string; args: Record<string, unknown> }> = [];
    McpStdioClient.prototype.callTool = async function (name, args) {
      attempts.push({ name, args });
      if (attempts.length === 1) throw new Error("temporary storage failure");
      return "observed at fixture.md";
    };
    try {
      const event = {
        messages: [{
          role: "assistant",
          content: [{ type: "text", text: "I found that the project uses SQLite." }],
        }],
      };
      await host.handlers.get("agent_end")!(event, {});
      assert.equal(attempts.length, 1);
      assert.ok(host.warnings.some((warning) => warning.includes("temporary storage failure")));

      await host.handlers.get("agent_end")!(event, {});
      assert.equal(attempts.length, 2, "an unsaved observation must be retried");
      assert.equal(attempts[0].name, "memory_capture");
      assert.deepEqual(attempts[1], attempts[0]);
      assert.equal(attempts[1].args.content, "I found that the project uses SQLite.");

      await host.handlers.get("agent_end")!(event, {});
      assert.equal(attempts.length, 2, "a saved observation must remain deduplicated");
    } finally {
      McpStdioClient.prototype.callTool = realCall;
      await host.handlers.get("gateway_stop")!();
    }
  });
});
