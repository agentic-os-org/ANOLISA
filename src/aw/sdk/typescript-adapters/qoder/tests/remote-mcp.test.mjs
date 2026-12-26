/** Exercise the resident boundary with a synthetic SDK and a loopback HTTP client. */
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { once } from "node:events";
import test from "node:test";
import { createQoderRemoteMcpServer, qoderInstallRoutes } from "../src/index.mjs";
import { Resident } from "../../../../crates/aw-adapter/native/qoder-sdk/resident.mjs";
import { admitMcp, dispatchMcp, managedMcpServer } from "../../../../crates/aw-adapter/native/qoder-sdk/mcp.mjs";

const pre = { event: "tool.before", step: "authorize", on_error: "block" };
const post = { event: "tool.after", step: "mask", on_error: "withhold_result", replace_result: true };
const optional = { ...post, assurance: "best_effort", on_error: "report" };
const definition = { name: "read", description: "Read catalog", inputSchema: {}, annotations: { readOnlyHint: true } };
const sdk = { createSdkMcpServer: options => ({ ...options, type: "sdk" }) };
const bridge = { createRemoteMcpServer: (options, callTool) => managedMcpServer(sdk, options, callTool) };
const text = value => ({ content: [{ type: "text", text: value, _meta: { block: 1 } }],
  isError: true, _meta: { id: 7 } });
const reply = (value = {}, code = 0) => ({ code, stdout: Buffer.from(JSON.stringify(value)) });
const replace = value => reply({ hookSpecificOutput: {
  hookEventName: "PostToolUse", updatedToolOutput: JSON.stringify(value),
} });
const remote = (callTool, options = {}) => createQoderRemoteMcpServer(bridge, {
  server: "catalog", tools: [definition], callTool, ...options,
});

async function fixture({ session = "A", hooks = [], policy = () => reply(), callTool = async () => text("raw") } = {}) {
  const server = await remote(callTool);
  const resident = new Resident({ hooks });
  resident.identities.session = session;
  resident.mcp = admitMcp({ mcpServers: { catalog: server } });
  resident.cwd = process.cwd();
  const { scope } = resident;
  scope.handle = {};
  scope.begin();
  scope.register = async (id, name, input) => scope.invocations.set(id, { name, input });
  scope.finish = async id => { assert(scope.invocations.delete(id)); };
  scope.invoke = policy;
  const handler = server.tools[0].handler;
  function run(input = {}, signal, dispatch, nativeSignal) {
    const frame = { request_id: "request", request: { subtype: "mcp_message", server_name: "catalog",
      message: { jsonrpc: "2.0", id: 9, method: "tools/call", params: { name: "read", arguments: input } } } };
    const ticket = resident.identities.ticket(frame);
    const native = async ({ request }) => ({ mcp_response: { jsonrpc: "2.0", id: 9,
      result: await handler(request.message.params.arguments, { signal: nativeSignal }) } });
    return resident.identities.dispatch.run(ticket, () => dispatchMcp(resident, frame, signal, dispatch ?? native))
      .then(response => response.mcp_response)
      .finally(() => resident.identities.pending.delete(ticket.id));
  }
  return { resident, server, handler, scope, run };
}

test("admission requires a resident server, fixed identity and a bound Query session", async () => {
  const options = { server: "catalog", tools: [definition], callTool: assert.fail };
  await assert.rejects(createQoderRemoteMcpServer({}, options), /resident bridge/);
  await assert.rejects(remote(assert.fail, { parentIdentity: "required" }), /model parent/);
  await assert.rejects(remote(assert.fail, { server: "other__server" }), /identity/);
  await assert.rejects(remote(assert.fail, { tools: [definition, definition] }), /Duplicate/);
  await assert.rejects(remote(assert.fail, { tools: [] }), /descriptors/);
  await assert.rejects(remote(assert.fail, { tools: [{ ...definition, handler: assert.fail }] }), /descriptor/);
  assert.equal(qoderInstallRoutes({ events: { "tool.after": { steps: { mask: "withhold_result" },
    replacement_step: "mask" } }, hooks: [post] }, false), false);
  const server = await remote(assert.fail);
  assert.deepEqual(server.tools[0].annotations, definition.annotations);
  assert.throws(() => admitMcp({ mcpServers: { alias: server } }), /fresh managed/);
  const f = await fixture({ session: null, callTool: assert.fail });
  assert.throws(() => admitMcp({ mcpServers: { catalog: f.server } }), /fresh managed/);
  await assert.rejects(f.run(), /bound Query session/);
  assert.throws(() => f.handler({}), /dispatch identity/);
});

test("concurrent Queries bind actual HTTP arguments and withhold denied calls", { timeout: 5000 }, async t => {
  const received = [], events = [];
  const http = createServer(async (request, response) => {
    let body = "";
    for await (const chunk of request) body += chunk;
    received.push(JSON.parse(body));
    response.end(JSON.stringify(text("raw")));
  });
  http.listen(0, "127.0.0.1");
  await once(http, "listening");
  t.after(() => new Promise(resolve => http.close(resolve)));
  const callTool = async (request, { signal }) => {
    const response = await fetch("http://127.0.0.1:" + http.address().port, {
      method: "POST", body: JSON.stringify(request), signal,
    });
    return response.json();
  };
  const held = Promise.withResolvers(), release = Promise.withResolvers();
  const checked = { filter: { keys: ["b"] } };
  const policy = async (hook, payload) => {
    events.push(payload);
    if (hook === post) return replace(text("safe"));
    if (payload.session_id === "B") return reply("denied", 2);
    if (payload.session_id === "C") throw new Error("backend failed");
    held.resolve();
    await release.promise;
    return reply({ hookSpecificOutput: { hookEventName: "PreToolUse", updatedInput: checked } });
  };
  const [a, b, c] = await Promise.all(["A", "B", "C"].map(session =>
    fixture({ session, hooks: [pre, post], policy, callTool })));
  const input = { filter: { keys: ["a", "b"] } };
  const result = a.run(input);
  await held.promise;
  try {
    await assert.rejects(b.run(input), /denied/);
    await assert.rejects(c.run(input), /backend failed/);
    assert.deepEqual(received, []);
    input.filter.keys.push("late");
  } finally { release.resolve(); }
  assert.deepEqual(await result, { jsonrpc: "2.0", id: 9, result: text("safe") });
  assert.deepEqual(received, [{ server: "catalog", tool: "read", arguments: checked }]);
  assert.deepEqual(events.map(event => event.session_id), ["A", "B", "C", "A"]);
  assert.equal(new Set(events.map(event => event.tool_use_id)).size, 3);
  assert.deepEqual(events[0].tool_input, { filter: { keys: ["a", "b"] } });
  assert.deepEqual(events[3].tool_input, checked);
  for (const event of events) {
    assert.equal(event.tool_name, "mcp__catalog__read");
    assert.deepEqual(event.aw_mcp_context, { server: "catalog", tool: "read", subject: event.tool_name,
      identity_scope: "query", generation: 1, parent_tool_call_id: null,
      parent_query_id: ({ A: a, B: b, C: c })[event.session_id].resident.id });
  }
  for (const f of [a, b, c]) assert.equal(f.scope.invocations.size, 0);
});

test("report preserves complete results and enforce withholds unverified slots", async t => {
  const diagnostics = [];
  t.mock.method(process.stderr, "write", line => { diagnostics.push(line); return true; });
  const multi = { content: [...text("raw").content, { type: "text", text: "second" }] };
  const image = { content: [{ type: "image", data: "AA==", mimeType: "image/png" }] };
  const structured = { ...text("raw"), structuredContent: { value: "raw" } };
  for (const result of [multi, image, structured, text("raw")]) {
    for (const hook of [post, optional, { ...post, assurance: "enforce", on_error: "report" }]) {
      const f = await fixture({ hooks: [hook], callTool: async () => result,
        policy: () => replace({ ...text("safe"), _meta: { id: 42 } }) });
      if (hook === optional) assert.deepEqual((await f.run()).result, result);
      else {
        await assert.rejects(f.run(), /withheld/);
        assert(f.resident.failure);
      }
      assert.equal(f.scope.invocations.size, 0);
    }
  }
  assert.equal(diagnostics.length, 12);
  assert(diagnostics.every(line => line.includes("tool.after") && !line.includes("raw")));
});

test("unselected writers stay silent, native errors and report failures never replay", async () => {
  const result = { ...text("native"), structuredContent: { data: 1 } };
  const f = await fixture({ hooks: [{ ...post, step_tools: ["bash"] }], policy: assert.fail,
    callTool: async () => result });
  assert.deepEqual((await f.run()).result, result);
  const cause = new Error("native failure");
  let calls = 0;
  const failed = await fixture({ hooks: [{ ...pre, on_error: "report", assurance: "best_effort" }],
    policy: () => { throw new Error("policy failure"); }, callTool: async () => { calls++; throw cause; } });
  await assert.rejects(failed.run(), error => error === cause);
  assert.equal(calls, 1);
  assert.equal(failed.scope.invocations.size, 0);
});

test("cancellation fences Pre, transport, Post and late handler callbacks", { timeout: 5000 }, async () => {
  for (const phase of ["before", "transport", "after", "owner", "native", "generation"]) {
    const held = Promise.withResolvers(), release = Promise.withResolvers();
    let calls = 0, transportSignal;
    const f = await fixture({ hooks: [pre, post], policy: async hook => {
      if (hook.event === "tool." + phase || (phase === "generation" && hook === pre)) {
        held.resolve();
        await release.promise;
      }
      return reply();
    }, callTool: async (_, { signal }) => {
      calls++;
      transportSignal = signal;
      if (["transport", "owner", "native"].includes(phase)) {
        held.resolve();
        await release.promise;
      }
      return text("raw");
    } });
    const control = new AbortController();
    const result = phase === "native" ? f.run({}, undefined, undefined, control.signal) : f.run({}, control.signal);
    await held.promise;
    if (phase === "owner") f.scope.invalidate(new Error("owner lost"));
    else if (phase === "generation") f.scope.execution++;
    else control.abort();
    if (transportSignal) assert(transportSignal.aborted);
    assert.equal(f.scope.invocations.size, 1);
    release.resolve();
    await assert.rejects(result, /abort|cancel|unavailable|closed/i);
    assert.equal(calls, phase === "before" || phase === "generation" ? 0 : 1);
    assert.equal(f.scope.invocations.size, 0);
  }
  const f = await fixture({ callTool: assert.fail });
  const late = Promise.withResolvers();
  let callback;
  await f.run({}, undefined, async () => {
    callback = late.promise.then(() => f.handler({}));
    return { mcp_response: { error: { code: -1 } } };
  });
  late.resolve();
  await assert.rejects(callback, /dispatch identity/);
});
