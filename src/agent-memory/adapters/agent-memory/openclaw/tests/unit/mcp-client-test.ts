/**
 * Unit tests for the MCP stdio client.
 *
 * Covers:
 * - `resolveMcpToolName` (the real TOOL_NAME_MAP via its exported wrapper)
 * - `buildChildEnv` allowlist behaviour
 * - Failed-handshake cleanup, retry framing and crash-loop accounting
 * - `McpStdioClient.stop()` safety on an unstarted client
 * - `callTool` rejection when the binary can't spawn
 * - Request-timer release on responses, write failures, exit and shutdown
 */

import { describe, it, type TestContext } from "node:test";
import assert from "node:assert/strict";
import type { ChildProcess } from "node:child_process";
import { EventEmitter, once } from "node:events";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { PassThrough } from "node:stream";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { McpStdioClient, buildChildEnv, resolveMcpToolName } from "../../src/mcp-client.js";

describe("resolveMcpToolName", () => {
  it("maps namespaced OpenClaw tools to native MCP names", () => {
    assert.equal(resolveMcpToolName("anolisa_memory_get"), "mem_read");
    assert.equal(resolveMcpToolName("anolisa_memory_search"), "memory_search");
  });

  it("passes native MCP names and identity-mapped contracts through", () => {
    assert.equal(resolveMcpToolName("memory_search"), "memory_search");
    assert.equal(resolveMcpToolName("memory_observe"), "memory_observe");
    assert.equal(resolveMcpToolName("memory_get_context"), "memory_get_context");
  });

  it("passes unknown names through unchanged", () => {
    assert.equal(resolveMcpToolName("future_tool"), "future_tool");
  });
});

describe("buildChildEnv", () => {
  it("keeps allow-listed exact vars", () => {
    const env = buildChildEnv(
      { PATH: "/usr/bin", HOME: "/home/u", FOO: "secret" } as any,
      {},
    );
    assert.equal(env.PATH, "/usr/bin");
    assert.equal(env.HOME, "/home/u");
    assert.equal(env.FOO, undefined);
  });

  it("keeps prefix-matched vars (MEMORY_*, RUST_*) + exact USER_ID", () => {
    const env = buildChildEnv(
      {
        MEMORY_PROFILE: "expert",
        RUST_LOG: "debug",
        USER_ID: "alice",
        AWS_SECRET_KEY: "leak",
      } as any,
      {},
    );
    assert.equal(env.MEMORY_PROFILE, "expert");
    assert.equal(env.RUST_LOG, "debug");
    assert.equal(env.USER_ID, "alice");
    assert.equal(env.AWS_SECRET_KEY, undefined);
  });

  it("keeps the generic OpenAI key isolated while forwarding the prefixed key", () => {
    const env = buildChildEnv(
      {
        MEMORY_EMBEDDING_BACKEND: "openai",
        MEMORY_OPENAI_API_KEY: "synthetic-embedding-key",
        OPENAI_API_KEY: "unrelated-secret",
        OPENAI_API_KEY_BACKUP: "unrelated-secret",
        OPENAI_API_KEY_2: "unrelated-secret",
        MY_OPENAI_API_KEY: "unrelated-secret",
        ANTHROPIC_API_KEY: "unrelated-secret",
        AWS_SECRET_ACCESS_KEY: "unrelated-secret",
      },
      {},
    );
    assert.equal(env.MEMORY_EMBEDDING_BACKEND, "openai");
    assert.equal(env.MEMORY_OPENAI_API_KEY, "synthetic-embedding-key");
    assert.equal(env.OPENAI_API_KEY, undefined);
    assert.equal(env.OPENAI_API_KEY_BACKUP, undefined);
    assert.equal(env.OPENAI_API_KEY_2, undefined);
    assert.equal(env.MY_OPENAI_API_KEY, undefined);
    assert.equal(env.ANTHROPIC_API_KEY, undefined);
    assert.equal(env.AWS_SECRET_ACCESS_KEY, undefined);
  });

  it("allows an explicit prefixed OpenAI key to override the parent", () => {
    const env = buildChildEnv(
      { OPENAI_API_KEY: "unrelated-secret", MEMORY_OPENAI_API_KEY: "parent-key" },
      { MEMORY_OPENAI_API_KEY: "explicit-key" },
    );
    assert.equal(env.MEMORY_OPENAI_API_KEY, "explicit-key");
    assert.equal(env.OPENAI_API_KEY, undefined);
  });

  it("does NOT leak USER_ID-prefixed look-alikes (regression for R6-2)", () => {
    // Earlier USER_ID was in the prefix list, so a startsWith match
    // would have let USER_IDX / USER_ID_FOO through. Now USER_ID is
    // an exact-match entry and only the literal name passes.
    const env = buildChildEnv(
      { USER_IDX: "leak", USER_ID_FOO: "leak2", USER_ID: "alice" } as any,
      {},
    );
    assert.equal(env.USER_ID, "alice");
    assert.equal(env.USER_IDX, undefined);
    assert.equal(env.USER_ID_FOO, undefined);
  });

  it("does NOT leak MEMORY-prefixed look-alikes that miss the underscore", () => {
    // MEMORYCACHE has no underscore, so it should not match `MEMORY_`.
    const env = buildChildEnv({ MEMORYCACHE: "leak", MEMORY_PROFILE: "advanced" } as any, {});
    assert.equal(env.MEMORY_PROFILE, "advanced");
    assert.equal(env.MEMORYCACHE, undefined);
  });

  it("plugin env overrides allow-listed parent value", () => {
    const env = buildChildEnv(
      { MEMORY_PROFILE: "basic", PATH: "/usr/bin" } as any,
      { MEMORY_PROFILE: "advanced" },
    );
    assert.equal(env.MEMORY_PROFILE, "advanced");
    assert.equal(env.PATH, "/usr/bin");
  });
});

describe("McpStdioClient", () => {
  const cfg = {
    binaryPath: "/nonexistent/agent-memory-binary",
    userId: "0",
    profile: "advanced" as const,
    maxReadBytes: 1_048_576,
    maxWriteBytes: 16_777_216,
    // Inert here — the binary never spawns — but part of AgentMemoryConfig,
    // which the client forwards as MEMORY_SESSION_ID / MEMORY_SESSION_DIR.
    sessionId: "ses_test",
    sessionDir: "/nonexistent/agent-memory-session-dir",
  };

  it("stop() is safe when the process was never started", async () => {
    const client = new McpStdioClient(cfg);
    await client.stop();
  });

  it("restarts after the previous worker left a partial stdout frame", async (context) => {
    const directory = await mkdtemp(join(tmpdir(), "memory-partial-frame-"));
    const binaryPath = join(directory, "mcp-server");
    const markerPath = join(directory, "first-worker");
    const client = new McpStdioClient({ ...cfg, binaryPath });
    context.after(async () => {
      await client.stop();
      await rm(directory, { recursive: true, force: true });
    });
    await writeFile(binaryPath, `#!${process.execPath}
const fs = require("node:fs");
const readline = require("node:readline");
const marker = ${JSON.stringify(markerPath)};
const first = !fs.existsSync(marker);
if (first) fs.writeFileSync(marker, "started");
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const request = JSON.parse(line);
  if (request.id === undefined) return;
  if (first && request.params?.arguments?.crash) process.exit(1);
  const initialized = request.method === "initialize";
  const result = initialized ? {} : {
    content: [{ type: "text", text: first ? "first" : "replacement" }],
  };
  const reply = JSON.stringify({ jsonrpc: "2.0", id: request.id, result }) + "\\n";
  fs.writeSync(1, first && !initialized ? reply + '{"jsonrpc":' : reply);
});
`, { mode: 0o700 });

    assert.equal(await client.callTool("memory_get_context", {}), "first");
    await assert.rejects(client.callTool("memory_get_context", { crash: true }), /process exited/);
    assert.equal(await client.callTool("memory_get_context", {}), "replacement");
  });

  for (const phase of ["initialize", "tool"]) {
    it(`recovers when the worker closes stdin during ${phase}`, {
      timeout: 10_000,
    }, async (context) => {
      const directory = await mkdtemp(join(tmpdir(), "memory-stdin-"));
      const binaryPath = join(directory, "worker.cjs");
      const log = join(directory, "requests");
      const client = new McpStdioClient({ ...cfg, binaryPath });
      context.after(async () => {
        await client.stop();
        await rm(directory, { recursive: true, force: true });
      });
      // Close the read end before replying. The host's next write then
      // hits a real broken pipe while the child is still alive.
      await writeFile(binaryPath, `#!${process.execPath}
const fs = require("node:fs");
const log = ${JSON.stringify(log)};
const first = !fs.existsSync(log);
setTimeout(() => process.exit(1), 15_000);
require("node:readline").createInterface({ input: process.stdin }).on("line", (line) => {
  const request = JSON.parse(line);
  if (request.id === undefined) return;
  const init = request.method === "initialize";
  const op = init ? "initialize" : request.params.arguments.op;
  fs.appendFileSync(log, op + "\\n");
  if (op === "pending") return;
  if (first && op === "${phase}") fs.closeSync(0);
  const result = init ? {} : { content: [{ type: "text", text: op }] };
  console.log(JSON.stringify({ jsonrpc: "2.0", id: request.id, result }));
});
`, { mode: 0o700 });

      const call = (op: string) => client.callTool("memory_get_context", { op });
      let pending: Promise<void> | undefined;
      if (phase === "tool") {
        pending = assert.rejects(call("pending"), /exited|stdin/);
        assert.equal(await call("tool"), "tool");
      }
      await assert.rejects(call("failed"), /stdin|EPIPE/);
      assert.equal(await call("retry"), "retry");
      await pending;
      const before = phase === "tool" ? ["initialize", "pending", "tool"] : ["initialize"];
      assert.deepEqual(
        (await readFile(log, "utf8")).trim().split("\n"),
        [...before, "initialize", "retry"],
      );
    });
  }

  for (const ignoreEof of [false, true]) {
    it(`stop() waits for ${ignoreEof ? "SIGKILL" : "stdin EOF"} before returning`, {
      timeout: 10_000,
    }, async (context) => {
      const directory = await mkdtemp(join(tmpdir(), "memory-stop-test-"));
      const binaryPath = join(directory, "mcp-server");
      const eofPath = join(directory, "eof");
      let childPid: number | undefined;
      context.after(async () => {
        if (childPid !== undefined) {
          try {
            process.kill(childPid, "SIGKILL");
          } catch (error) {
            assert.equal((error as NodeJS.ErrnoException).code, "ESRCH");
          }
        }
        await rm(directory, { recursive: true, force: true });
      });
      await writeFile(binaryPath, `#!${process.execPath}
const readline = require("node:readline");
const fs = require("node:fs");
setInterval(() => {}, 1000);
process.on("SIGTERM", () => {});
process.stdin.on("end", () => {
  if (${ignoreEof}) return;
  fs.writeFileSync(${JSON.stringify(eofPath)}, "eof");
  process.exit(0);
});
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const request = JSON.parse(line);
  if (request.id === undefined) return;
  const result = request.method === "initialize" ? {} : {
    content: [{ type: "text", text: String(process.pid) }],
  };
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: request.id, result }) + "\\n");
});
`, { mode: 0o700 });
      const client = new McpStdioClient({ ...cfg, binaryPath });
      childPid = Number(await client.callTool("memory_get_context", {}));
      assert.ok(Number.isSafeInteger(childPid) && childPid > 0);

      await client.stop();

      assert.throws(() => process.kill(childPid!, 0), { code: "ESRCH" });
      if (!ignoreEof) {
        assert.equal(await readFile(eofPath, "utf8"), "eof");
      }
      await client.stop();
    });
  }

  // GH-4863: a failed initialize handshake used to leave the worker we had
  // just spawned alive while `initialized` stayed false. The next tool call
  // then spawned a replacement and overwrote `this.proc`, orphaning the
  // first worker where `stop()` could no longer reach it — and leaving its
  // exit handler behind to be booked as a crash whenever it finally died.
  const handshakes = [
    { kind: "error", label: "a JSON-RPC error" },
    { kind: "null", label: "an empty result" },
  ] as const;
  for (const { kind: handshake, label } of handshakes) {
    it(`releases the worker when initialize returns ${label}`, {
      timeout: 20_000,
    }, async (context) => {
      const directory = await mkdtemp(join(tmpdir(), "memory-init-fail-"));
      const binaryPath = join(directory, "mcp-server");
      const pidPath = join(directory, "pids");
      let pids: number[] = [];
      context.after(async () => {
        for (const pid of pids) {
          try {
            process.kill(pid, "SIGKILL");
          } catch (error) {
            assert.equal((error as NodeJS.ErrnoException).code, "ESRCH");
          }
        }
        await rm(directory, { recursive: true, force: true });
      });
      const failedInitialize = handshake === "error"
        ? `{ jsonrpc: "2.0", id: request.id,
             error: { code: -32603, message: "handshake boom" } }`
        : `{ jsonrpc: "2.0", id: request.id, result: null }`;
      await writeFile(binaryPath, `#!${process.execPath}
const fs = require("node:fs");
const readline = require("node:readline");
fs.appendFileSync(${JSON.stringify(pidPath)}, process.pid + "\\n");
// Shared across respawns, so only the very first worker fails its handshake
// and the retry on the same client can succeed.
const counterPath = ${JSON.stringify(pidPath)} + ".n";
const attempt = Number(fs.existsSync(counterPath) ? fs.readFileSync(counterPath, "utf8") : 0) + 1;
fs.writeFileSync(counterPath, String(attempt));
setInterval(() => {}, 1000);
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const request = JSON.parse(line);
  if (request.id === undefined) return;
  if (request.method === "initialize" && attempt === 1) {
    process.stdout.write(JSON.stringify(${failedInitialize}) + "\\n");
    return;
  }
  const result = request.method === "initialize" ? {} : {
    content: [{ type: "text", text: "ready" }],
  };
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: request.id, result }) + "\\n");
});
`, { mode: 0o700 });

      const client = new McpStdioClient({ ...cfg, binaryPath });
      const spawnedPids = async (): Promise<number[]> =>
        (await readFile(pidPath, "utf8")).split("\n").filter(Boolean).map(Number);
      const assertGone = (pid: number) =>
        assert.throws(() => process.kill(pid, 0), { code: "ESRCH" }, `worker ${pid} is still alive`);

      // 1. The handshake failure reaches the caller unchanged — releasing
      //    the worker must not replace it with a teardown error.
      let failure: unknown;
      try {
        await client.callTool("memory_get_context", {});
      } catch (error) {
        failure = error;
      }
      assert.ok(failure instanceof Error, "callTool must reject");
      assert.match(
        failure.message,
        handshake === "error"
          ? /JSON-RPC error -32603: handshake boom/
          : /initialize handshake returned no result/,
      );

      // 2. That worker is already gone, and no replacement was spawned
      //    behind the caller's back.
      pids = await spawnedPids();
      assert.equal(pids.length, 1, "exactly one worker spawned for the failed handshake");
      assertGone(pids[0]);

      // 3. The same client still recovers — the deliberate teardown is not
      //    booked as a crash, so the respawn budget is untouched.
      assert.equal(await client.callTool("memory_get_context", {}), "ready");
      pids = await spawnedPids();
      assert.equal(pids.length, 2, "the retry spawns exactly one replacement");

      // 4. ...and stop() reaches every worker it ever started.
      await client.stop();
      for (const pid of pids) assertGone(pid);
      await client.stop();
    });
  }

  for (const firstResult of ["error", "empty", "fragment", "cleanup-error", "exit"] as const) {
    it(`releases a failed initialize worker (${firstResult})`, { timeout: 30_000 }, async (context) => {
      const directory = await mkdtemp(join(tmpdir(), "memory-mcp-init-"));
      const binaryPath = join(directory, "worker.cjs");
      const marker = join(directory, "workers");
      const client = new McpStdioClient({ ...cfg, binaryPath });
      const stop = client.stop.bind(client);
      let retiring: ChildProcess | undefined;
      context.after(async () => {
        await stop().catch(() => {});
        if (retiring && retiring.exitCode === null && retiring.signalCode === null) {
          retiring.kill("SIGKILL");
        }
        await rm(directory, { recursive: true, force: true });
      });
      if (firstResult === "cleanup-error") {
        context.mock.method(client, "stop", async () => {
          retiring = Reflect.get(client, "proc") as ChildProcess;
          await stop();
          throw new Error("cleanup failed");
        });
      }
      await writeFile(binaryPath, `#!${process.execPath}
const fs = require("node:fs");
const readline = require("node:readline");
const marker = ${JSON.stringify(marker)};
const first = !fs.existsSync(marker);
const mode = ${JSON.stringify(firstResult)};
fs.appendFileSync(marker, String(process.pid) + "\\n");
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const request = JSON.parse(line);
  if (request.id === undefined) return;
  if (mode === "exit") process.exit(1);
  let response;
  if (request.method === "initialize" && first) {
    if (mode === "fragment") {
      process.stdout.write('{"jsonrpc":"2.0","id":');
      return;
    }
    response = mode === "empty" ? { result: null }
      : { error: { code: -32001, message: "initialization failed" } };
  } else {
    response = { result: request.method === "initialize" ? {}
      : { content: [{ type: "text", text: "reinitialized" }] } };
  }
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: request.id, ...response }) + "\\n");
});
`, { mode: 0o700 });
      if (firstResult === "exit") {
        for (let attempt = 0; attempt < 3; attempt++) {
          await assert.rejects(client.callTool("memory_get_context", {}), /code=1/);
        }
        await assert.rejects(client.callTool("memory_get_context", {}), /gave up after 3/);
        assert.equal((await readFile(marker, "utf8")).trim().split("\n").length, 3);
        return;
      }
      const expected = firstResult === "empty" ? /initialize handshake returned no result/
        : firstResult === "fragment" ? /initialize.*timed out/
        : /JSON-RPC error -32001: initialization failed/;
      await assert.rejects(client.callTool("memory_get_context", {}), expected);
      const firstPid = Number((await readFile(marker, "utf8")).trim());
      assert.ok(Number.isSafeInteger(firstPid) && firstPid > 0);
      assert.throws(() => process.kill(firstPid, 0), { code: "ESRCH" },
        "failed worker must exit before startup rejects");
      assert.equal(await client.callTool("memory_get_context", {}), "reinitialized");
      if (firstResult === "cleanup-error") {
        assert.ok(retiring);
        const current = Reflect.get(client, "proc") as ChildProcess;
        assert.notEqual(current, retiring);
        // A delayed event from the retired worker must not detach the replacement.
        retiring.emit("error", new Error("late worker error"));
        assert.equal(Reflect.get(client, "proc"), current);
        assert.equal(await client.callTool("memory_get_context", {}), "reinitialized");
      }
      assert.equal((await readFile(marker, "utf8")).trim().split("\n").length, 2);
    });
  }

  it("decodes a reply the pipe splits inside a multibyte character", {
    timeout: 30_000,
  }, async (context) => {
    // Regression for #4694: every stdout chunk used to be decoded on its own
    // with `Buffer.toString("utf8")`, so a chunk boundary landing inside a
    // multibyte character replaced both halves with U+FFFD before JSON.parse
    // ever ran, and the tool result came back corrupted.
    //
    // The reply below is far larger than the 64 KiB pipe buffer, so the child
    // cannot hand it over in one piece and the parent must read it in several
    // chunks — that is what makes the split reproducible instead of scheduler
    // dependent. The payload alternates a 3-byte and a 4-byte code point
    // (7 bytes per unit), so consecutive 64 KiB boundaries cannot all land on
    // a code point boundary: per-chunk decoding has to corrupt the text.
    const directory = await mkdtemp(join(tmpdir(), "memory-unicode-test-"));
    const binaryPath = join(directory, "mcp-server");
    let childPid: number | undefined;
    context.after(async () => {
      if (childPid !== undefined) {
        try {
          process.kill(childPid, "SIGKILL");
        } catch (error) {
          assert.equal((error as NodeJS.ErrnoException).code, "ESRCH");
        }
      }
      await rm(directory, { recursive: true, force: true });
    });

    const units = 36_000;
    const expected = String.fromCodePoint(0x8bb0, 0x1f9e0).repeat(units);
    await writeFile(
      binaryPath,
      `#!${process.execPath}
const readline = require("node:readline");
setInterval(() => {}, 1000);
const TEXT = String.fromCodePoint(0x8bb0, 0x1f9e0).repeat(${units});
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const request = JSON.parse(line);
  if (request.id === undefined) return;
  const result =
    request.method === "initialize"
      ? {}
      : {
          content: [
            { type: "text", text: TEXT },
            { type: "text", text: String(process.pid) },
          ],
        };
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: request.id, result }) + "\\n");
});
`,
      { mode: 0o700 },
    );

    const client = new McpStdioClient({ ...cfg, binaryPath });
    const reply = await client.callTool("memory_get_context", {});
    const lastNewline = reply.lastIndexOf("\n");
    childPid = Number(reply.slice(lastNewline + 1));
    const text = reply.slice(0, lastNewline);

    assert.equal(text.length, expected.length);
    assert.ok(
      !text.includes("\ufffd"),
      "reply contains a U+FFFD replacement character: the pipe split a multibyte character",
    );
    assert.equal(text, expected);

    await client.stop();
  });

  describe("stderr buffering", () => {
    function capture(context: TestContext) {
      const client = new McpStdioClient(cfg);
      const output: string[] = [];
      context.mock.method(console, "error", (message: string) => output.push(message));
      const buffer = client as unknown as {
        appendStderr(chunk: string): void;
        flushStderr(): void;
        stderrRing: string[];
        stderrRingBytes: number;
        stderrFlushTimer: NodeJS.Timeout | null;
      };
      context.after(() => buffer.flushStderr());
      return { buffer, output };
    }

    it("flushes worker stderr through the timer and on shutdown", {
      timeout: 15_000,
    }, async (context) => {
      const directory = await mkdtemp(join(tmpdir(), "memory-stderr-worker-"));
      const binaryPath = join(directory, "mcp-server");
      let client: McpStdioClient | undefined;
      let childPid: number | undefined;

      context.after(async () => {
        try {
          await client?.dispose();
        } finally {
          try {
            if (childPid !== undefined) {
              try {
                process.kill(childPid, "SIGKILL");
              } catch (error) {
                assert.equal((error as NodeJS.ErrnoException).code, "ESRCH");
              }
            }
          } finally {
            await rm(directory, { recursive: true, force: true });
          }
        }
      });

      const output: string[] = [];
      context.mock.method(console, "error", (message: unknown) => {
        output.push(String(message));
      });
      // Retain real timer behavior, including Timeout.unref().
      const scheduled = context.mock.method(globalThis, "setTimeout");
      const cleared = context.mock.method(globalThis, "clearTimeout");
      await writeFile(binaryPath, [
        "#!" + process.execPath,
        'const readline = require("node:readline");',
        'setInterval(() => {}, 1000);',
        'process.stdin.on("end", () => process.exit(0));',
        'readline.createInterface({ input: process.stdin }).on("line", (line) => {',
        '  const request = JSON.parse(line);',
        '  if (request.id === undefined) return;',
        '  const reply = (result) => {',
        '    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: request.id, result }) + "\\n");',
        '  };',
        '  if (request.method === "initialize") { reply({}); return; }',
        '  const diagnostic = request.params.arguments.phase === "long"',
        '    ? "记🧠".repeat(16000) + " STDERR_LONG_END\\n"',
        '    : "STDERR_STOP_END\\n";',
        '  process.stderr.write(diagnostic, () => {',
        '    reply({ content: [{ type: "text", text: String(process.pid) }] });',
        '  });',
        '});',
      ].join("\n"), { mode: 0o700 });

      client = new McpStdioClient({ ...cfg, binaryPath });
      const buffered = client as unknown as {
        stderrRing: string[];
        stderrRingBytes: number;
        stderrFlushTimer: NodeJS.Timeout | null;
      };
      async function waitForDiagnostic(marker: string): Promise<void> {
        const deadline = Date.now() + 2500;
        while (Date.now() < deadline) {
          const latest = buffered.stderrRing[buffered.stderrRing.length - 1];
          if (latest?.endsWith(marker)) return;
          await new Promise<void>(resolve => setTimeout(resolve, 10));
        }
        assert.fail("stderr did not reach " + marker);
      }

      childPid = Number(await client.callTool("memory_get_context", { phase: "long" }));
      assert.ok(Number.isSafeInteger(childPid) && childPid > 0);
      // The two pipes are independent: the RPC reply does not establish
      // that the stderr listener has already processed the final chunk.
      await waitForDiagnostic("STDERR_LONG_END");
      const firstTimers = scheduled.mock.calls.filter(call => call.arguments[1] === 5000);
      assert.equal(firstTimers.length, 1);
      assert.equal(output.length, 0, "stderr must wait for its flush");
      // Trigger the callback actually registered by the stream handler.
      (firstTimers[0].arguments[0] as () => void)();

      const prefix = "[agent-memory stderr] ";
      const diagnostics = output
        .filter(line => line.startsWith(prefix) && !line.startsWith(prefix + "("))
        .map(line => line.slice(prefix.length));
      assert.ok(diagnostics.length > 0);
      assert.ok(diagnostics.some(line => line.endsWith("STDERR_LONG_END")));
      assert.ok(diagnostics.every(line => Buffer.byteLength(line, "utf8") <= 4096));
      assert.ok(diagnostics.every(line => !line.includes("\ufffd")));
      assert.ok(
        diagnostics.reduce((bytes, line) => bytes + Buffer.byteLength(line, "utf8"), 0) <= 65536,
      );
      assert.ok(output.some(line => /truncated [1-9]\d* oversized lines/.test(line)));
      assert.equal(buffered.stderrRingBytes, 0);
      assert.equal(buffered.stderrFlushTimer, null);
      assert.ok(cleared.mock.calls.some(call => call.arguments[0] === firstTimers[0].result));

      const afterFirstFlush = output.length;
      assert.equal(
        Number(await client.callTool("memory_get_context", { phase: "stop" })),
        childPid,
      );
      await waitForDiagnostic("STDERR_STOP_END");
      const secondTimers = scheduled.mock.calls.filter(call => call.arguments[1] === 5000);
      assert.equal(secondTimers.length, 2);
      assert.equal(output.length, afterFirstFlush);
      await client.stop();

      assert.throws(() => process.kill(childPid!, 0), { code: "ESRCH" });
      assert.deepEqual(
        output.slice(afterFirstFlush).filter(line => line.startsWith(prefix)),
        [prefix + "STDERR_STOP_END"],
      );
      assert.equal(buffered.stderrRing.length, 0);
      assert.equal(buffered.stderrRingBytes, 0);
      assert.equal(buffered.stderrFlushTimer, null);
      assert.ok(cleared.mock.calls.some(call => call.arguments[0] === secondTimers[1].result));
      const afterStop = output.length;
      await client.stop();
      assert.equal(output.length, afterStop);
    });

    it("bounds a single long chunk and keeps the most recent diagnostic", (context) => {
      const { buffer, output } = capture(context);
      buffer.appendStderr("x".repeat(2 * 1024 * 1024) + " latest failure");
      assert.equal(buffer.stderrRing.length, 1);
      assert.equal(buffer.stderrRingBytes, 4096);
      assert.equal(Buffer.byteLength(buffer.stderrRing[0], "utf8"), 4096);
      assert.ok(buffer.stderrRing[0].endsWith(" latest failure"));

      const retained = buffer.stderrRing[0];
      buffer.flushStderr();
      assert.match(output[0], /truncated 1 oversized lines/);
      assert.equal(output[1], "[agent-memory stderr] " + retained);
      // The flush released both retained data and its pending timer.
      assert.equal(buffer.stderrRing.length, 0);
      assert.equal(buffer.stderrRingBytes, 0);
      assert.equal(buffer.stderrFlushTimer, null);
    });

    it("does not split Unicode code points at the retained suffix boundary", (context) => {
      const { buffer, output } = capture(context);
      const diagnostic = "记🧠".repeat(2000) + " done";
      buffer.appendStderr(diagnostic);
      const retained = buffer.stderrRing[0];
      assert.ok(Buffer.byteLength(retained, "utf8") <= 4096);
      assert.ok(diagnostic.endsWith(retained));
      assert.ok(!retained.includes("\ufffd"));
      assert.equal(Buffer.from(retained, "utf8").toString("utf8"), retained);

      buffer.flushStderr();
      assert.match(output[0], /truncated 1 oversized lines/);
      assert.equal(output[1], "[agent-memory stderr] " + retained);
    });

    it("enforces the total byte budget while retaining the latest entries", (context) => {
      const { buffer, output } = capture(context);
      const lines = Array.from(
        { length: 32 },
        (_, i) => String(i).padStart(2, "0") + "x".repeat(4094),
      );
      buffer.appendStderr(lines.join("\n"));
      assert.deepEqual(buffer.stderrRing, lines.slice(-16));
      assert.equal(buffer.stderrRingBytes, 65536);

      buffer.flushStderr();
      assert.match(output[0], /dropped 16 earlier lines/);
      assert.deepEqual(output.slice(1), lines.slice(-16).map(line => "[agent-memory stderr] " + line));
    });

    it("still limits short entries to 64 across multiple chunks", (context) => {
      const { buffer, output } = capture(context);
      const lines = Array.from({ length: 80 }, (_, i) => "line-" + i);
      for (const line of lines) buffer.appendStderr(line + "\n");
      assert.deepEqual(buffer.stderrRing, lines.slice(-64));
      assert.equal(
        buffer.stderrRingBytes,
        lines.slice(-64).reduce((sum, line) => sum + Buffer.byteLength(line, "utf8"), 0),
      );

      buffer.flushStderr();
      assert.match(output[0], /dropped 16 earlier lines/);
      assert.equal(output.length, 65);
    });

    it("resets byte accounting and truncation notices after each flush", (context) => {
      const { buffer, output } = capture(context);
      buffer.appendStderr("old".repeat(5000));
      buffer.flushStderr();
      const previousOutput = output.length;
      buffer.appendStderr("new diagnostic");
      assert.equal(buffer.stderrRingBytes, Buffer.byteLength("new diagnostic", "utf8"));
      buffer.flushStderr();
      buffer.flushStderr();
      assert.deepEqual(output.slice(previousOutput), ["[agent-memory stderr] new diagnostic"]);
      assert.equal(buffer.stderrRingBytes, 0);
      assert.equal(buffer.stderrFlushTimer, null);
    });
  });


  it("stop rejects a forced-termination failure without an uncaught exception", {
    timeout: 10_000,
  }, async (context) => {
    const directory = await mkdtemp(join(tmpdir(), "memory-kill-error-"));
    const binaryPath = join(directory, "worker.cjs");
    const client = new McpStdioClient({ ...cfg, binaryPath });
    let child: ChildProcess | undefined;
    context.after(async () => {
      context.mock.restoreAll();
      if (child && child.exitCode === null && child.signalCode === null) {
        const exited = new Promise<void>((resolve) => child!.once("exit", () => resolve()));
        child.kill("SIGKILL");
        await exited;
      }
      await rm(directory, { recursive: true, force: true });
    });
    await writeFile(binaryPath, `#!${process.execPath}
const readline = require("node:readline");
setInterval(() => {}, 1000);
process.on("SIGTERM", () => {});
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const request = JSON.parse(line);
  if (request.id === undefined) return;
  const result = request.method === "initialize" ? {} : {
    content: [{ type: "text", text: String(process.pid) }],
  };
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: request.id, result }) + "\\n");
});
`, { mode: 0o700 });
    const pid = Number(await client.callTool("memory_get_context", {}));
    assert.ok(Number.isSafeInteger(pid) && pid > 0);
    child = Reflect.get(client, "proc") as ChildProcess;
    const kill = child.kill.bind(child);
    const failure = new Error("fixture SIGKILL failure");
    context.mock.method(child, "kill", (signal?: NodeJS.Signals | number) => {
      if (signal === "SIGKILL") throw failure;
      return kill(signal);
    });
    await assert.rejects(client.stop(), (error) => error === failure);
    assert.doesNotThrow(() => process.kill(pid, 0), "a failed kill is not reported as successful exit");
  });

  for (const retry of ["succeeds", "fails"] as const) {
    it(`preserves the initialize error when the termination retry ${retry}`, {
      timeout: 15_000,
    }, async (context) => {
      const directory = await mkdtemp(join(tmpdir(), "memory-init-retry-"));
      const binaryPath = join(directory, "worker.cjs");
      const client = new McpStdioClient({ ...cfg, binaryPath });
      let child: ChildProcess | undefined;
      context.after(async () => {
        context.mock.restoreAll();
        if (child && child.exitCode === null && child.signalCode === null) {
          const exited = once(child, "exit");
          child.kill("SIGKILL");
          await exited;
        }
        await rm(directory, { recursive: true, force: true });
      });
      await writeFile(binaryPath, `#!${process.execPath}
const readline = require("node:readline");
// Keep the failed worker alive across both SIGTERM and stdin EOF.
setInterval(() => {}, 1000);
process.on("SIGTERM", () => {});
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const { id, method } = JSON.parse(line);
  if (method !== "initialize") return;
  const error = { code: -32000, message: "fixture init failure" };
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, error }) + "\\n");
});
`, { mode: 0o700 });

      const call = client.callTool("memory_get_context", {});
      child = Reflect.get(client, "proc") as ChildProcess;
      const pid = child.pid;
      assert.ok(pid);
      const kill = child.kill.bind(child);
      let attempts = 0;
      context.mock.method(child, "kill", (signal?: NodeJS.Signals | number) => {
        if (signal === "SIGKILL") {
          attempts++;
          if (attempts === 1 || retry === "fails") {
            throw new Error("fixture kill failure");
          }
        }
        return kill(signal);
      });
      await assert.rejects(call, /JSON-RPC error -32000: fixture init failure/);
      assert.equal(attempts, 2);
      if (retry === "succeeds") {
        assert.equal(child.signalCode, "SIGKILL");
        assert.throws(() => process.kill(pid, 0), { code: "ESRCH" });
      } else {
        assert.equal(Reflect.get(client, "proc"), child, "stop can still reach the live worker");
      }
    });
  }

  for (const resultMode of ["success", "error", "exit", "stop", "write-error"] as const) {
    it(`releases request timers after worker ${resultMode}`, { timeout: 10_000 }, async (context) => {
      const directory = await mkdtemp(join(tmpdir(), "memory-mcp-timers-"));
      const binaryPath = join(directory, "worker.cjs");
      const timers = new Set<ReturnType<typeof setTimeout>>();
      const realTimeout = globalThis.setTimeout;
      const realClear = globalThis.clearTimeout;
      const client = new McpStdioClient({ ...cfg, binaryPath });
      context.after(async () => {
        try { await client.stop(); } finally {
          for (const timer of timers) realClear(timer);
          context.mock.restoreAll();
          await rm(directory, { recursive: true, force: true });
        }
      });
      await writeFile(binaryPath, `#!${process.execPath}
const readline = require("node:readline");
const mode = ${JSON.stringify(resultMode)};
process.stderr.write("fixture diagnostic\\n");
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const request = JSON.parse(line);
  if (request.id === undefined) return;
  if (request.method !== "initialize" && mode === "exit") process.exit(9);
  if (mode === "stop" && request.params?.arguments?.wait) return;
  const reply = request.method === "initialize" ? { result: {} }
    : mode === "error" ? { error: { code: -32000, message: "test failure" } }
    : { result: { content: [{ type: "text", text: "memory result" }] } };
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: request.id, ...reply }) + "\\n");
});
`, { mode: 0o700 });
      context.mock.method(globalThis, "setTimeout", (
        callback: (...args: unknown[]) => void, delay?: number, ...args: unknown[]
      ) => {
        const timer = realTimeout(callback, delay, ...args);
        // Only initialize and memory_get_context deadlines, not stderr or
        // shutdown watchdog timers (the fixture intentionally emits stderr).
        if (delay === 10_000 || delay === 120_000) timers.add(timer);
        return timer;
      });
      context.mock.method(globalThis, "clearTimeout", (timer: ReturnType<typeof setTimeout>) => {
        timers.delete(timer);
        realClear(timer);
      });
      if (resultMode === "error" || resultMode === "exit") {
        await assert.rejects(client.callTool("memory_get_context", {}),
          resultMode === "error" ? /test failure/ : /code=9/);
      } else {
        for (let index = 0; index < 10; index++) {
          assert.equal(await client.callTool("memory_get_context", {}), "memory result");
          assert.equal(timers.size, 0, "completed calls release request timers");
        }
        if (resultMode === "stop") {
          const rejected = assert.rejects(client.callTool("memory_get_context", { wait: true }), Error);
          await new Promise<void>((resolve) => setImmediate(resolve));
          assert.equal(timers.size, 1, "one call is outstanding before stop");
          await client.stop();
          await rejected;
        } else if (resultMode === "write-error") {
          const child = Reflect.get(client, "proc") as ChildProcess;
          assert.ok(child.stdin);
          context.mock.method(child.stdin, "write", (_payload: string, callback: (error: Error) => void) => {
            queueMicrotask(() => callback(new Error("fixture write failure")));
            return false;
          });
          await assert.rejects(client.callTool("memory_get_context", {}), /Failed to write.*fixture write failure/);
        }
      }
      assert.equal(timers.size, 0, "terminal paths release request timers");
    });
  }

  it("counts stdin EPIPE teardown toward the respawn circuit breaker", async () => {
    const client = new McpStdioClient(cfg);
    let spawned = 0;

    type MockChild = EventEmitter & {
      exitCode: number | null;
      signalCode: NodeJS.Signals | null;
      killed: boolean;
      stdin: PassThrough;
      stdout: PassThrough;
      stderr: PassThrough;
      kill: (signal?: NodeJS.Signals | number) => boolean;
    };

    function createEpipeChild(): ChildProcess {
      spawned++;
      const stdin = new PassThrough();
      const stdout = new PassThrough();
      const stderr = new PassThrough();
      const child = Object.assign(new EventEmitter(), {
        exitCode: null as number | null,
        signalCode: null as NodeJS.Signals | null,
        killed: false,
        stdin,
        stdout,
        stderr,
        kill(signal?: NodeJS.Signals | number): boolean {
          child.killed = true;
          child.signalCode = typeof signal === "string" ? signal : "SIGTERM";
          // Deliver exit from a macrotask so doStart()'s catch -> releaseWorker()
          // -> stop() runs while teardown is still in flight, matching real Node.
          setTimeout(() => child.emit("exit", null, child.signalCode), 0);
          return true;
        },
      }) as MockChild;
      stdin.write = ((_chunk: unknown, cb?: (err?: Error | null) => void) => {
        const err = Object.assign(new Error("write EPIPE"), { code: "EPIPE" });
        queueMicrotask(() => {
          stdin.emit("error", err);
          if (typeof cb === "function") cb(err);
        });
        return false;
      }) as unknown as typeof stdin.write;
      return child as unknown as ChildProcess;
    }

    (client as unknown as { spawnProcess: () => void }).spawnProcess = () => {
      const child = createEpipeChild();
      (client as unknown as { attachChildListeners: (c: ChildProcess) => void })
        .attachChildListeners(child);
    };

    for (let attempt = 1; attempt <= 3; attempt++) {
      await assert.rejects(
        client.callTool("memory_get_context", {}),
        /Failed to write to agent-memory stdin: write EPIPE/,
      );
      // Let the async EPIPE teardown complete and deliver the exit event.
      await new Promise<void>((resolve) => setTimeout(resolve, 20));
      assert.equal(Reflect.get(client, "respawnAttempts"), attempt);
    }

    assert.equal(spawned, 3);
    assert.equal(Reflect.get(client, "giveUp"), true);
    await assert.rejects(
      client.callTool("memory_get_context", {}),
      /gave up after 3 respawn attempts/,
    );
    assert.equal(spawned, 3, "circuit breaker must stop respawning after 3 EPIPE failures");
  });

  it("does not leak deliberate stop state from a failed stop onto a new worker", async () => {
    const client = new McpStdioClient(cfg);

    const makeMockChild = (failKill: boolean): ChildProcess => {
      const child = Object.assign(new EventEmitter(), {
        exitCode: null as number | null,
        signalCode: null as NodeJS.Signals | null,
        killed: false,
        stdin: new PassThrough(),
        stdout: new PassThrough(),
        stderr: new PassThrough(),
        kill(): boolean {
          if (failKill) throw new Error("EPERM kill failed");
          child.killed = true;
          child.signalCode = "SIGTERM";
          queueMicrotask(() => child.emit("exit", null, "SIGTERM"));
          return true;
        },
      });
      return child as unknown as ChildProcess;
    };

    const child1 = makeMockChild(true);
    Reflect.set(client, "proc", child1);
    await assert.rejects(client.stop(), /EPERM kill failed/);

    // Replace with a fresh worker; an unexpected crash must still be counted.
    const child2 = makeMockChild(false);
    Reflect.set(client, "proc", child2);
    Reflect.set(client, "initialized", true);
    (
      client as unknown as {
        handleExit: (c: ChildProcess, code: number | null, signal: string | null) => void;
      }
    ).handleExit(child2, 1, null);
    assert.equal(Reflect.get(client, "respawnAttempts"), 1);

    // Explicit stop on a third worker must still NOT increment respawnAttempts.
    const child3 = makeMockChild(false);
    (client as unknown as { attachChildListeners: (c: ChildProcess) => void })
      .attachChildListeners(child3);
    await client.stop();
    assert.equal(Reflect.get(client, "respawnAttempts"), 1);
  });

  it("callTool rejects with a real error when the binary cannot spawn", async () => {
    const client = new McpStdioClient(cfg);
    try {
      await client.callTool("memory_search", { query: "x" });
      assert.fail("expected callTool to reject");
    } catch (err: any) {
      // Error surfaces from spawn (ENOENT) or the initialize timeout.
      assert.ok(err instanceof Error);
      assert.ok(err.message.length > 0);
    } finally {
      await client.stop();
    }
  });
});
