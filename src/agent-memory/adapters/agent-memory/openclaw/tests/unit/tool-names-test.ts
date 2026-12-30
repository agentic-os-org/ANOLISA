/** Pin the OpenClaw names independently of the internal MCP operations. */
import { it, type TestContext } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import plugin from "../../src/index.js";
import { McpStdioClient, resolveMcpToolName } from "../../src/mcp-client.js";

it("registers distinct tools and routes ANOLISA reads to the existing MCP backend", async (t) => {
  const sessionDir = fs.mkdtempSync(
    path.join(os.tmpdir(), "memory-tool-names-"),
  );
  t.after(() => fs.rmSync(sessionDir, { recursive: true, force: true }));
  type Tool = {
    name: string;
    parameters: {
      required: string[];
      properties: Record<string, { type: string }>;
    };
    execute: (
      id: string,
      params: Record<string, unknown>,
    ) => Promise<{ content: { text: string }[] }>;
  };
  const tools = new Map<string, Tool>();
  let promptBuilder: () => string[] = () => [];
  const calls: { name: string; params: unknown }[] = [];
  t.mock.method(
    McpStdioClient.prototype,
    "callTool",
    async (name: string, params: unknown) => {
      calls.push({ name: resolveMcpToolName(name), params });
      return resolveMcpToolName(name) === "memory_search"
        ? JSON.stringify([
            { path: "notes/seed.md", score: 1, snippet: "ANOLISA-SEED" },
          ])
        : "ANOLISA-SEED";
    },
  );
  plugin.register({
    pluginConfig: { binaryPath: process.execPath, userId: "1000", sessionDir },
    resolvePath: (p: string) => p,
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    on() {},
    registerTool(spec: Tool, options: { names: string[] }) {
      assert.deepEqual(options.names, [spec.name]);
      tools.set(spec.name, spec);
    },
    registerMemoryCapability(capability: { promptBuilder: () => string[] }) {
      promptBuilder = capability.promptBuilder;
    },
    registerMemoryCorpusSupplement() {},
  } as never);

  const manifest = JSON.parse(
    fs.readFileSync(
      new URL("../../openclaw.plugin.json", import.meta.url),
      "utf8",
    ),
  );
  assert.deepEqual(
    [...tools.keys()].sort(),
    manifest.contracts.tools.toSorted(),
  );
  for (const name of tools.keys()) {
    assert.ok(
      manifest.toolMetadata?.[name]?.profiles?.includes("coding"),
      `registered memory contract ${name} must be available in coding conversations`,
    );
  }
  assert.equal(tools.has("memory_search"), false);
  assert.equal(tools.has("memory_get"), false);
  const prompt = promptBuilder().join("\n");
  assert.match(prompt, /`anolisa_memory_search\(query/);
  assert.match(prompt, /`anolisa_memory_get`/);
  assert.match(
    prompt,
    /OpenClaw's `memory_search` and `memory_get` belong to its own memory backend/,
  );

  const search = await tools
    .get("anolisa_memory_search")!
    .execute("search", { query: "ANOLISA-SEED" });
  assert.match(search.content[0].text, /ANOLISA-SEED/);
  const read = await tools
    .get("anolisa_memory_get")!
    .execute("read", { path: "notes/seed.md" });
  assert.equal(read.content[0].text, "ANOLISA-SEED");
  assert.deepEqual(calls, [
    { name: "memory_search", params: { query: "ANOLISA-SEED" } },
    { name: "mem_read", params: { path: "notes/seed.md" } },
  ]);

  // Keep the model-facing Tool Search example executable against the
  // registered contract, including its required MCP input.
  const example = /```json\n([^`]+)\n```/.exec(prompt);
  assert.ok(example, "memory guidance must include a Tool Search call example");
  const { id, args } = JSON.parse(example[1]);
  assert.equal(id, `openclaw:${manifest.id}:memory_observe`);
  const observe = tools.get("memory_observe")!;
  for (const key of observe.parameters.required) {
    assert.ok(Object.hasOwn(args, key), `example is missing required ${key}`);
  }
  for (const [key, value] of Object.entries(args)) {
    assert.equal(typeof value, observe.parameters.properties[key]?.type, key);
  }
  const observed = await observe.execute("observe-example", args);
  assert.equal(observed.content[0].text, "ANOLISA-SEED");
  assert.deepEqual(calls.at(-1), { name: "memory_observe", params: args });
});

function registerTools(t: TestContext, callTool: () => Promise<string>) {
  const sessionDir = fs.mkdtempSync(
    path.join(os.tmpdir(), "memory-tool-results-"),
  );
  t.after(() => fs.rmSync(sessionDir, { recursive: true, force: true }));

  type Tool = {
    name: string;
    execute: (
      id: string,
      params: Record<string, unknown>,
    ) => Promise<{
      content: { type: string; text: string }[];
      details?: Record<string, unknown>;
    }>;
  };
  const tools = new Map<string, Tool>();
  const warnings: string[] = [];
  t.mock.method(McpStdioClient.prototype, "callTool", callTool);
  plugin.register({
    pluginConfig: { binaryPath: process.execPath, userId: "1000", sessionDir },
    resolvePath: (p: string) => p,
    logger: {
      info() {},
      warn(msg: string) {
        warnings.push(msg);
      },
      error() {},
      debug() {},
    },
    on() {},
    registerTool(spec: Tool) {
      tools.set(spec.name, spec);
    },
    registerMemoryCapability() {},
    registerMemoryCorpusSupplement() {},
  } as never);

  // Ignore any registration-time warnings (e.g. retiring the previous test's client).
  warnings.length = 0;
  return { tools, warnings };
}

it("marks rejected memory calls as tool errors for OpenClaw", async (t) => {
  const { tools } = registerTools(t, async () => {
    throw new Error("request refused");
  });
  for (const [name, params, label] of [
    ["anolisa_memory_search", { query: "seed", mode: "hybrid" }, "Search"],
    ["anolisa_memory_get", { path: "notes/seed.md" }, "Read"],
    ["memory_observe", { content: "seed" }, "Observe"],
    ["memory_get_context", { max_tokens: 128 }, "Context"],
  ] as const) {
    const result = await tools.get(name)!.execute(name, params);
    assert.equal(result.details?.status, "error", name);
    assert.equal(result.details?.error, "request refused");
    assert.equal(result.content[0].text, `${label} error: request refused`);
    if (name === "anolisa_memory_search") {
      assert.deepEqual(result.details?.debug, {
        backend: "agent-memory",
        effectiveMode: "hybrid",
      });
    }
  }
});

it("treats empty JSON array memory_search results as zero hits rather than non-JSON suppression", async (t) => {
  const replies = ["[]", "debug noise on stdout", '{"unexpected":true}'];
  let idx = 0;
  const { tools, warnings } = registerTools(t, async () => replies[idx++]);
  const searchTool = tools.get("anolisa_memory_search")!;

  // 1. Valid zero-hit JSON array "[]" must NOT be suppressed as non-JSON
  const emptyResult = await searchTool.execute("empty-1", {
    query: "nonexistent-topic",
    mode: "hybrid",
  });
  assert.equal(emptyResult.content[0].text, "(no matching memories found)");
  assert.deepEqual(emptyResult.details, {
    debug: { backend: "agent-memory", effectiveMode: "hybrid" },
    count: 0,
    suspiciousCount: 0,
  });
  assert.equal(warnings.length, 0);

  // 2. Non-JSON stdout must still be suppressed and logged
  const nonJsonResult = await searchTool.execute("bad-1", { query: "noise" });
  assert.match(nonJsonResult.content[0].text, /non-JSON result; suppressed/);
  assert.deepEqual(nonJsonResult.details, { suppressed: true });
  assert.equal(warnings.length, 1);

  // 3. Valid JSON that is not an array must still be suppressed and logged
  const nonArrayResult = await searchTool.execute("bad-2", { query: "obj" });
  assert.match(nonArrayResult.content[0].text, /non-JSON result; suppressed/);
  assert.deepEqual(nonArrayResult.details, { suppressed: true });
  assert.equal(warnings.length, 2);
});
