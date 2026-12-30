/** Real resident bridge and Service with deterministic SDK and mcporter doubles. */
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { runFixture } from "@qoder-ai/qoder-agent-sdk";

const bridgeUrl = pathToFileURL(process.env.AW_QODER_SDK_BRIDGE);
const bridge = await import(bridgeUrl);
const { createQoderRemoteMcpServer } = await import(pathToFileURL(process.env.QODER_TEST_ADAPTER));
const sessions = JSON.parse(process.env.QODER_TEST_SESSIONS);
if (sessions.includes("lost")) {
  // Drop only the real final reply, after the Service has confirmed the rewrite.
  const { Scope } = await import(new URL("./scope.mjs", bridgeUrl));
  const invoke = Scope.prototype.invoke;
  Scope.prototype.invoke = async function (hook, payload, signal) {
    const reply = await invoke.call(this, hook, payload, signal);
    if (payload.session_id === "lost" && hook.step === "check") {
      assert.deepEqual(JSON.parse(reply.stdout).hookSpecificOutput.updatedInput.filter.keys, ["b"]);
      throw new Error("callback_timeout");
    }
    return reply;
  };
}
const calls = [];
const queries = [];
async function start(session) {
  const catalog = await createQoderRemoteMcpServer(bridge, {
    server: "catalog",
    tools: ["read", "list"].map(name => ({ name, description: name, inputSchema: {} })),
    async callTool(request, { signal }) {
      signal.throwIfAborted();
      calls.push(request);
      const text = session === "large" ? "x".repeat(360000) :
        ["small", "unchanged"].includes(session) ? "x".repeat(60) : "private";
      const result = { content: [{ type: "text", text }], isError: false, _meta: { page: 2 } };
      if (session === "structured") result.structuredContent = { original: "private" };
      return result;
    },
  });
  queries.push(await bridge.createQuery({ prompt: "fixture", options: {
    settingSources: [], cwd: process.cwd(), mcpServers: { catalog }, fixtureSession: session,
    fixtureTool: session === "other" ? "list" : "read",
  } }));
  // Capture the synthetic SDK's current Query before starting the next one.
  return { result: runFixture().catch(error => ({ error: error.message })) };
}

try {
  const started = [];
  for (const session of sessions) started.push(await start(session));
  const results = await Promise.all(started.map(item => item.result));
  process.stdout.write(JSON.stringify({ calls, results }));
} finally {
  await Promise.all(queries.map(query => query.close()));
}
