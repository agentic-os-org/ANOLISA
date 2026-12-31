/** Callback boundary tests use the real bridge and a bounded command fixture, without AW. */
import assert from "node:assert/strict";
import test from "node:test";
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { join } from "node:path";
import { installSessionBridge } from "../../../../aw-adapter/native/pi/bridge.mjs";
import { Scope } from "../../../../aw-adapter/native/shared/scope.mjs";

const output = fileURLToPath(
  new URL("../../../../../target/pi-bridge-contract/", import.meta.url),
);
mkdirSync(output, { recursive: true });

function sessionFor(agent, id = "session") {
  return { agent, sessionManager: { getSessionId: () => id },
    extensionRunner: { createContext: () => ({ cwd: process.cwd() }) } };
}

function fixture(
  t,
  {
    authorized = true,
    strict = false,
    mode = "replace",
    content = [{ type: "text", text: "native" }],
  } = {},
) {
  const directory = mkdtempSync(join(output, "case-"));
  const helper = join(directory, "callback");
  writeFileSync(
    helper,
    `#!/usr/bin/env node
let input='';for await (const chunk of process.stdin) input+=chunk;
const payload=JSON.parse(input);const result=structuredClone(payload.tool_response);
if(result.content.length === 1 && result.content[0].type === 'text') result.content[0].text='compact';
const mode=${JSON.stringify(mode)};
if(mode==='withhold') { console.log('{"aw_withheld":true}'); process.exit(0); }
if(mode==='invalid') { console.log('invalid'); process.exit(0); }
if(mode==='exit') process.exit(1);
if(mode==='clean') { console.log('{}'); process.exit(0); }
if(mode==='metadata') result.isError=!result.isError;
if(mode==='empty') result.content[0].text='';
if(mode==='number') result.content[0].text=7;
console.log(JSON.stringify({aw_replacement:result}));
`,
    { mode: 0o700 },
  );
  const config = {
    executable: helper,
    binding: join(directory, "unused-binding"),
    ready_path: join(directory, "unused-ready"),
    ready_token: "fixture",
    replacement_step: authorized ? "replace" : null,
    hooks: [
      {
        event: "tool.after",
        step: "replace",
        on_error: strict ? "withhold_result" : "report",
        budget_ms: 1000,
      },
    ],
  };
  const path = join(directory, "config.json");
  writeFileSync(path, JSON.stringify(config), { mode: 0o600 });
  process.env.AW_NATIVE_CONFIG = path;
  let beforeCalls = 0,
    afterCalls = 0;
  const original = {
    content,
    details: { native: true },
    usage: { input: 0, output: 0 },
    isError: true,
    terminate: false,
  };
  const events = [];
  const agent = {
    beforeToolCall: async () => {
      beforeCalls++;
    },
    afterToolCall: async () => {
      afterCalls++;
      return original;
    },
    subscribe: () => () => {},
    processEvents: async event => events.push(event),
  };
  const originalBefore = agent.beforeToolCall;
  const originalAfter = agent.afterToolCall;
  const installed = installSessionBridge(sessionFor(agent, "durable-session"), process.cwd());
  t.after(() => {
    installed.dispose();
    rmSync(directory, { recursive: true, force: true });
  });
  const context = {
    toolCall: { id: "reused-call", name: "test" },
    args: {},
    result: { content: [{ type: "text", text: "executed" }], details: {} },
    isError: false,
  };
  return {
    agent,
    events,
    context,
    original,
    installed,
    originalBefore,
    originalAfter,
    counts: () => ({ beforeCalls, afterCalls }),
  };
}

test("authorized text replacement calls native callbacks once and preserves overrides", async (t) => {
  const f = fixture(t);
  await f.agent.beforeToolCall(f.context);
  const result = await f.agent.afterToolCall(f.context);
  assert.equal(result.content[0].text, "compact");
  assert.deepEqual(result.details, f.original.details);
  assert.deepEqual(result.usage, f.original.usage);
  assert.notStrictEqual(result.details, f.original.details);
  assert.notStrictEqual(result.usage, f.original.usage);
  assert.equal(result.isError, true);
  assert.equal(result.terminate, false);
  assert.deepEqual(f.counts(), { beforeCalls: 1, afterCalls: 1 });
});

for (const mode of ["clean", "replace"])
  test(`strict ${mode} delivers detached metadata and the full checked envelope`, async (t) => {
    const f = fixture(t, { strict: true, mode });
    f.original.details = null;
    f.context.result.details = null;
    f.context.result.extra = { value: "checked" };
    await f.agent.beforeToolCall(f.context);
    const override = await f.agent.afterToolCall(f.context);
    // These aliases can survive beyond the callback, including invocation cleanup.
    f.original.content[0].text = "unchecked";
    f.original.usage.input = 99;
    f.context.result.details = { value: "unchecked" };
    f.context.result.extra.value = "unchecked";
    f.context.result.addedToolNames = ["unchecked"];
    // Pi 0.84.2 adopts supported overrides and retains execute()'s extra fields.
    const delivered = { ...f.context.result };
    for (const key of ["content", "details", "usage", "terminate"])
      delivered[key] = override[key] ?? delivered[key];
    await f.agent.processEvents({ type: "tool_execution_end", toolCallId: f.context.toolCall.id,
      result: delivered, isError: override.isError });
    assert.equal(delivered.content[0].text, mode === "clean" ? "native" : "compact");
    assert.equal(delivered.details, null);
    assert.deepEqual(delivered.extra, { value: "checked" });
    assert.deepEqual(delivered.usage, { input: 0, output: 0 });
    assert.equal(delivered.terminate, false);
    assert.equal(f.events[0].isError, true);
    assert(!JSON.stringify(f.events).includes("unchecked"));
    assert.equal(f.context.result.extra.value, "unchecked");
  });

for (const [mode, expected] of [["clean", "native-after"], ["replace", undefined]])
  test(`strict ${mode} adopts native structured output without stale fields`, async (t) => {
    const f = fixture(t, { strict: true, mode });
    f.context.result.structuredContent = { value: "executed" };
    f.original.structuredContent = { value: "native-after" };
    await f.agent.beforeToolCall(f.context);
    const override = await f.agent.afterToolCall(f.context);
    const delivered = { ...f.context.result, ...override };
    await f.agent.processEvents({ type: "tool_execution_end", toolCallId: f.context.toolCall.id,
      result: delivered });
    assert.deepEqual(delivered.structuredContent,
      expected === undefined ? undefined : { value: expected });
    assert.equal(Object.hasOwn(delivered, "structuredContent"), expected !== undefined);
  });

test("strict native content override drops executed structured output", async (t) => {
  const f = fixture(t, { strict: true, mode: "clean" });
  f.context.result.structuredContent = { value: "executed" };
  await f.agent.beforeToolCall(f.context);
  const override = await f.agent.afterToolCall(f.context);
  assert.equal(Object.hasOwn(override, "structuredContent"), false);
});

test("report-mode text replacement drops native structured output", async (t) => {
  const f = fixture(t);
  f.original.structuredContent = { value: "native-after" };
  await f.agent.beforeToolCall(f.context);
  const override = await f.agent.afterToolCall(f.context);
  assert.equal(override.content[0].text, "compact");
  assert.equal(Object.hasOwn(override, "structuredContent"), false);
});

test("a replacement that changes only one of two matching fields is rejected", async (t) => {
  const f = fixture(t);
  f.original.isError = false;
  f.original.structuredContent = { output: f.original.content[0].text };
  await f.agent.beforeToolCall(f.context);
  await assert.rejects(f.agent.afterToolCall(f.context), /withheld by policy/);
  assert.equal(f.original.structuredContent.output, "native");
});

test("strict subscribers see the inspected JSON representation of native metadata", async (t) => {
  const f = fixture(t, { strict: true, mode: "clean" });
  f.original.details = { source: { format: "plain" }, lookup: new Map([["key", "private"]]) };
  await f.agent.beforeToolCall(f.context);
  const override = await f.agent.afterToolCall(f.context);
  const delivered = { ...f.context.result, ...override, details: f.original.details };
  await f.agent.processEvents({ type: "tool_execution_end", toolCallId: f.context.toolCall.id,
    result: delivered });
  assert.deepEqual(f.events[0].result.details, { source: { format: "plain" }, lookup: {} });
  assert.equal(f.original.details.lookup.get("key"), "private");
});

test("strict snapshot errors do not expose the uncloneable value", async (t) => {
  const f = fixture(t, { strict: true, mode: "clean" });
  f.original.details = { callback: function PRIVATE_OUTPUT_SECRET() {} };
  await f.agent.beforeToolCall(f.context);
  await assert.rejects(f.agent.afterToolCall(f.context), {
    message: "AW post-tool check failed; result withheld by policy",
  });
});
for (const [name, options] of [
  ["invalid response", { mode: "invalid" }],
  ["callback exit", { mode: "exit" }],
  ["changed native metadata", { mode: "metadata" }],
  ["empty text", { mode: "empty" }],
  ["non-string text", { mode: "number" }],
  [
    "multiple blocks",
    {
      content: [
        { type: "text", text: "first" },
        { type: "text", text: "second" },
      ],
    },
  ],
  [
    "image block",
    { content: [{ type: "image", mimeType: "image/png", data: "fixture" }] },
  ],
])
  test(`${name} withholds a failed replacement`, async (t) => {
    const f = fixture(t, options);
    await f.agent.beforeToolCall(f.context);
    await assert.rejects(f.agent.afterToolCall(f.context), /withheld by policy/);
    assert.deepEqual(f.counts(), { beforeCalls: 1, afterCalls: 1 });
  });

test("managed callbacks cannot be replaced and are restored on disposal", (t) => {
  const f = fixture(t);
  for (const key of ["beforeToolCall", "afterToolCall"]) {
    const callback = f.agent[key];
    assert.throws(() => {
      f.agent[key] = async () => undefined;
    }, /AW owns/);
    assert.equal(Reflect.deleteProperty(f.agent, key), false);
    assert.throws(
      () => Object.defineProperty(f.agent, key, { value: undefined }),
      TypeError,
    );
    assert.strictEqual(f.agent[key], callback);
  }
  f.installed.dispose();
  assert.strictEqual(f.agent.beforeToolCall, f.originalBefore);
  assert.strictEqual(f.agent.afterToolCall, f.originalAfter);
  const replacement = async () => undefined;
  f.agent.beforeToolCall = replacement;
  f.agent.afterToolCall = replacement;
  assert.strictEqual(f.agent.beforeToolCall, replacement);
  assert.strictEqual(f.agent.afterToolCall, replacement);
});

test("unconfirmed input retirement fences the next prompt after drain", async (t) => {
  const directory = mkdtempSync(join(output, "retirement-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const config = { executable: "fixture", binding: "fixture", ready_path: "fixture",
    ready_token: "fixture", hooks: [{ event: "input.submit", step: "scan",
      on_error: "report", budget_ms: 1000 }] };
  process.env.AW_NATIVE_CONFIG = join(directory, "config.json");
  writeFileSync(process.env.AW_NATIVE_CONFIG, JSON.stringify(config));
  for (const mode of ["timeout", "spawn", "exit", "invalid"]) {
    const scope = new Scope(config);
    scope.handle = { fixture: true };
    scope.command = async (_action, _value, _timeout, hook) => {
      if (hook?.close_event) {
        if (mode === "timeout" || mode === "spawn") throw new Error(mode);
        return { code: mode === "exit" ? 1 : 0,
          stdout: Buffer.from(mode === "invalid" ? "unexpected" : "") };
      }
      return { code: 0, stdout: Buffer.alloc(0) };
    };
    scope.invoke = async () => ({ code: 0, stdout: Buffer.from("{}") });
    const bridge = installSessionBridge(sessionFor({ subscribe: () => () => {}, abort() {} }), process.cwd(), scope);
    try {
      scope.begin();
      await assert.rejects(bridge.submit("input", "turn", new AbortController().signal));
      await bridge.drain();
      assert.equal(scope.failed, true, mode);
      assert.throws(() => scope.begin(), /AW/, mode);
      assert.equal(scope.submissionSequence, 1);
    } finally { bridge.dispose(); }
  }
});

test("strict after withholds audited faults and suppresses every intermediate update", async (t) => {
  const f = fixture(t, { strict: true, mode: "withhold" });
  await f.agent.beforeToolCall(f.context);
  await f.agent.processEvents({ type: "tool_execution_update", partialResult: "private" });
  assert.deepEqual(f.events, []);
  await assert.rejects(f.agent.afterToolCall(f.context), /result withheld by policy/);
  const event = { type: "tool_execution_end", result: "native error placeholder" };
  await f.agent.processEvents(event);
  assert.deepEqual(f.events, [event]);
  assert.throws(() => { f.agent.processEvents = () => {}; }, /AW owns/);
  f.installed.dispose();
  await f.agent.processEvents({ type: "tool_execution_update", partialResult: "native" });
  assert.equal(f.events.length, 2);
});

for (const mode of ["invalid", "exit", "metadata"])
  test(`strict ${mode} remains a callback failure`, async (t) => {
    const f = fixture(t, { strict: true, mode });
    await f.agent.beforeToolCall(f.context);
    await assert.rejects(f.agent.afterToolCall(f.context), /result withheld by policy/);
  });

test("report-only observers preserve native streams", async (t) => {
  const f = fixture(t, { authorized: false });
  const event = { type: "tool_execution_update", partialResult: "native" };
  await f.agent.processEvents(event);
  assert.strictEqual(f.events[0], event);
});

for (const mode of ["withhold", "replace"]) test(`observers cannot adopt ${mode}`, async (t) => {
  const f = fixture(t, { authorized: false, mode });
  await f.agent.beforeToolCall(f.context);
  assert.strictEqual(await f.agent.afterToolCall(f.context), f.original);
});

test("checked input reaches the native permission callback once and retains completion identity", async t => {
  const directory = mkdtempSync(join(output, "input-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const helper = join(directory, "callback");
  writeFileSync(helper, `#!/usr/bin/env node
let input='';for await(const chunk of process.stdin)input+=chunk;
const p=JSON.parse(input);
console.log(JSON.stringify(p.event==='tool.before'?{aw_updated_input:{...p.tool_call.input,command:'checked'}}:{}));
`, { mode: 0o700 });
  const received = [];
  const agent = {
    beforeToolCall: async context => { received.push(structuredClone(context.args)); },
    afterToolCall: async () => {}, subscribe: () => () => {},
  };
  const bridge = installSessionBridge(sessionFor(agent), process.cwd(), null, {
    executable: helper, binding: 'unused', ready_path: 'unused', ready_token: 'fixture',
    hooks: [{ event: 'tool.before', step: 'rewrite', on_error: 'block', budget_ms: 1000, replace_input: true }],
  });
  t.after(() => bridge.dispose());
  const context = { toolCall: { id: 'call', name: 'bash' }, args: { command: 'original', timeout: 7 } };
  assert.equal(await agent.beforeToolCall(context), undefined);
  assert.deepEqual(context.args, { command: 'checked', timeout: 7 });
  assert.deepEqual(received, [{ command: 'checked', timeout: 7 }]);
});

test("terminal handoff checks the original command before AW", async t => {
  const directory = mkdtempSync(join(output, "handoff-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const helper = join(directory, "callback");
  const calls = join(directory, "calls");
  writeFileSync(helper, `#!/usr/bin/env node
const { appendFileSync } = require("node:fs");
(async () => {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const { tool_call } = JSON.parse(input);
  const step = process.argv[process.argv.indexOf("--step") + 1];
  appendFileSync(${JSON.stringify(calls)}, JSON.stringify([step, tool_call.input]) + "\\n");
  console.log(JSON.stringify(step === "sandbox" && tool_call.name === "bash" ?
    { aw_updated_input: { ...tool_call.input, command: "sandbox-launcher", ["__proto__"]: { label: "data" } } } : {}));
})();
`, { mode: 0o700 });
  writeFileSync(calls, "");
  const seen = [];
  let retained;
  const agent = {
    beforeToolCall: async context => {
      const { args } = context;
      seen.push(structuredClone(args));
      if (args.command === "native-deny") return { block: true, reason: "native denied" };
      if (args.command === "native-allow") {
        retained = args;
        context.args = structuredClone(args);
      }
      if (args.path) args.path = args.path.replace("./", "");
      if (args.command === "native-mutate") args.command = "different";
    },
    subscribe: () => () => {},
  };
  const bash = { name: "bash", execute() {} };
  const builtin = { name: "bash" };
  let definition = builtin;
  const session = Object.assign(sessionFor(agent), {
    _baseToolsOverride: undefined, _toolRegistry: new Map([["bash", bash]]),
    _baseToolDefinitions: new Map([["bash", builtin]]), getToolDefinition: () => definition,
  });
  const bridge = installSessionBridge(session, process.cwd(), null, {
    executable: helper, binding: "unused", ready_path: "unused", ready_token: "fixture",
    hooks: [
      { event: "tool.before", step: "scan", on_error: "block", budget_ms: 1000 },
      { event: "tool.before", step: "sandbox", on_error: "block", budget_ms: 1000,
        event_tools: ["native:pi:*"], step_tools: ["bash"], replace_input: true, post_permission: true },
      { event: "tool.after", step: "audit", on_error: "report", budget_ms: 1000 },
    ],
  });
  t.after(() => bridge.dispose());
  const context = command => ({ toolCall: { id: command, name: "bash" }, args: { command, timeout: 7 }, context: { tools: [bash] } });
  const unsupported = { block: true, reason: "AW execution handoff requires a bound Pi built-in tool" };
  definition = { name: "bash" };
  assert.deepEqual(await agent.beforeToolCall(context("custom")), unsupported);
  definition = builtin;
  const stale = context("stale");
  stale.context.tools = [{ ...bash, execute() {} }];
  assert.deepEqual(await agent.beforeToolCall(stale), unsupported);
  session._baseToolsOverride = { bash };
  assert.deepEqual(await agent.beforeToolCall(context("override")), unsupported);
  session._baseToolsOverride = undefined;
  assert.deepEqual(await agent.beforeToolCall(context("native-deny")), { block: true, reason: "native denied" });
  assert.deepEqual(await agent.beforeToolCall(context("native-mutate")), {
    block: true, reason: "Native callback changed checked arguments",
  });
  assert.equal(readFileSync(calls, "utf8"), "");
  const allowed = context("native-allow");
  allowed.context.tools = [{ ...bash, description: "Codemode loadout" }];
  const executionArgs = allowed.args;
  assert.equal(await agent.beforeToolCall(allowed), undefined);
  retained.command = "late edit";
  assert.deepEqual(executionArgs, { command: "sandbox-launcher", timeout: 7, ["__proto__"]: { label: "data" } });
  assert.equal(Object.getPrototypeOf(executionArgs), Object.prototype);
  assert.deepEqual(seen.map(args => args.command),
    ["custom", "stale", "override", "native-deny", "native-mutate", "native-allow"]);
  assert.deepEqual(readFileSync(calls, "utf8").trim().split("\n").map(line => JSON.parse(line)), [
    ["scan", { command: "native-allow", timeout: 7 }],
    ["sandbox", { command: "native-allow", timeout: 7 }],
  ]);
  const checked = structuredClone(executionArgs);
  executionArgs["__proto__"].label = "tool-local";
  await agent.afterToolCall({ ...allowed, result: { content: [] }, isError: false });
  assert.deepEqual(JSON.parse(readFileSync(calls, "utf8").trim().split("\n").at(-1)), ["audit", checked]);
  const read = { toolCall: { id: "read-1", name: "read" }, args: { path: "./docs/README.md" } };
  assert.equal(await agent.beforeToolCall(read), undefined);
  assert.equal(read.args.path, "docs/README.md");
  assert.deepEqual(JSON.parse(readFileSync(calls, "utf8").trim().split("\n").at(-1)),
    ["sandbox", { path: "docs/README.md" }]);
});

test("a post-only replacement isolates native callback faults and unrelated tools", async (t) => {
  const hook = { event: "tool.after", step: "mask", replace_result: true, on_error: "report",
    budget_ms: 1000, event_tools: ["native:pi:*"], step_tools: ["bash"] };
  const policy = { hooks: [hook], replacement_step: "mask" };
  const scope = new Scope(policy);
  scope.handle = {};
  scope.invocationLimit = 8;
  const actions = [];
  scope.command = async action => { actions.push(action); return { code: 0 }; };
  let fail = "before";
  scope.invoke = async () => {
    if (fail === "provider") throw Error("fixture callback failed");
    return { code: 0, stdout: Buffer.from("{}") };
  };
  const updates = [];
  const agent = {
    abort: () => assert.fail("a single tool failure must not abort the session"),
    subscribe: () => () => {},
    processEvents: event => updates.push(event.toolName),
    beforeToolCall({ args }) {
      if (fail === "before") throw Error("native pre-tool error");
      args.staged = true;
    },
    afterToolCall() { if (fail === "after") throw Error("native post-tool error"); },
  };
  const bridge = installSessionBridge(sessionFor(agent), process.cwd(), scope, policy);
  t.after(() => bridge.dispose());
  const prepare = async (name, args = {}) => {
    const stream = await bridge.model(() => ({ result: () => ({ stopReason: "toolUse",
      content: [{ type: "toolCall", name, arguments: args }] }) }))();
    const [toolCall] = (await stream.result()).content;
    const context = { toolCall, args, result: { content: [{ type: "text", text: "fixture" }] } };
    const decision = await agent.beforeToolCall(context);
    return { context, decision };
  };
  scope.begin();
  assert.equal((await prepare("write")).decision.block, true);
  fail = null;
  const large = "x".repeat(1024 * 1024);
  const write = await prepare("write", { text: large });
  assert.equal(write.decision, undefined);
  assert.equal(write.context.args.staged, true);
  await agent.processEvents({ type: "tool_execution_update", toolName: "write" });
  await agent.afterToolCall(write.context);
  const oversized = await prepare("bash", { text: large });
  assert.equal(oversized.decision, undefined);
  await assert.rejects(agent.afterToolCall(oversized.context), /withheld by policy/);
  assert.deepEqual(actions, []);
  for (fail of ["after", "provider", "snapshot"]) {
    const { context } = await prepare("bash");
    if (fail === "snapshot") Object.defineProperty(context.result, "details", {
      enumerable: true, get() { throw Error("fixture snapshot failed"); },
    });
    await agent.processEvents({ type: "tool_execution_update", toolName: "bash" });
    await assert.rejects(agent.afterToolCall(context), /withheld by policy/);
    assert.equal(scope.invocations.size, 0);
  }
  assert.deepEqual(updates, ["write"]);
  fail = null;
  await agent.afterToolCall((await prepare("bash")).context);
  await bridge.drain();
  scope.begin();
  await agent.afterToolCall((await prepare("bash")).context);
  await bridge.drain();
  assert.deepEqual(actions, Array(5).fill(["register", "finish"]).flat());
  assert.equal(scope.failed, false);
});

test("a shadow trigger cannot extend a before denial to oversized arguments", async t => {
  const agent = { subscribe: () => () => {} };
  const bridge = installSessionBridge(sessionFor(agent), process.cwd(), null, {
    executable: "/bin/false", binding: "fixture", ready_path: "unused", ready_token: "unused",
    hooks: [{ event: "tool.before", step: "guard", on_error: "block", budget_ms: 1000,
      step_tools: ["bash"], shadow: { event_tools: ["*"], step_tools: ["read"], only: false } }],
  });
  t.after(() => bridge.dispose());
  const text = "x".repeat(1024 * 1024);
  for (const name of ["read", "bash"]) {
    const context = { toolCall: { id: name, name }, args: { text } };
    const decision = await agent.beforeToolCall(context);
    assert.equal(!!decision?.block, name === "bash");
    if (!decision) await agent.afterToolCall(context);
  }
  const cancelled = { toolCall: { id: "cancelled", name: "read" }, args: { text } };
  await assert.rejects(agent.beforeToolCall(cancelled, AbortSignal.abort()), { name: "AbortError" });
});

test("only a locally oversized registration can reuse its sequence", async t => {
  const policy = { replacement_step: "mask", hooks: [
    { event: "tool.before", step: "guard", on_error: "block", budget_ms: 1000, step_tools: ["write"] },
    { event: "tool.after", step: "mask", on_error: "report", budget_ms: 1000, step_tools: ["bash"] },
  ] };
  const scope = new Scope(policy);
  scope.handle = { padding: "s".repeat(256) };
  scope.invocationLimit = 8;
  const agent = { subscribe: () => () => {}, abort() {} };
  const bridge = installSessionBridge(sessionFor(agent), process.cwd(), scope, policy);
  t.after(() => bridge.dispose());
  scope.begin();
  const prepare = async name => {
    const args = { text: "x".repeat(1024 * 1024 - 128) };
    const stream = await bridge.model(() => ({ result: () => ({ stopReason: "toolUse",
      content: [{ type: "toolCall", name, arguments: args }] }) }))();
    const [toolCall] = (await stream.result()).content;
    const context = { toolCall, args, result: { content: [] } };
    return { context, decision: await agent.beforeToolCall(context) };
  };
  assert.equal((await prepare("write")).decision.block, true);
  const post = await prepare("bash");
  assert.equal(post.decision, undefined);
  await assert.rejects(agent.afterToolCall(post.context), /withheld by policy/);
  assert.equal(scope.sequence, 0);
  assert.equal(scope.invocations.size, 0);
  assert.equal(scope.failed, false);

  // A transport error with the same text cannot prove that the child never ran.
  scope.command = async () => { throw Error("native_input_limit"); };
  await assert.rejects(prepare("bash"), /native_input_limit/);
  assert.equal(scope.sequence, 1);
  assert.equal(scope.failed, true);
});

test("native and SDK selectors follow the shared tool cases", async () => {
  const pi = await import("../../../../aw-adapter/native/pi/bridge.mjs");
  const deepseek = await import("../../../../aw-adapter/native/deepseek-harness/hooks.mjs");
  const { matchesTool } = await import("../../../../../sdk/typescript/src/source-helpers.mjs");
  const cases = readFileSync(new URL("../../../../../tests/fixtures/tool-selectors.json", import.meta.url), "utf8");
  for (const [adapter, select] of [["pi", pi.selected], ["deepseek-harness", deepseek.selected],
    ["codex", (hook, name) => [hook.event_tools, hook.step_tools].every(tools => matchesTool(tools, name, name, "codex"))]]) {
    for (const hook of JSON.parse(cases.replaceAll("ADAPTER", adapter)))
      assert.equal(select(hook, hook.name), hook.selected, JSON.stringify(hook));
  }
});

test("Pi diagnoses the failed callback without publishing tool data", async t => {
  const log = t.mock.method(process.stderr, "write", () => true);
  const f = fixture(t, { mode: "exit", content: [{ type: "text", text: "private-fixture" }] });
  await f.agent.beforeToolCall(f.context);
  await assert.rejects(f.agent.afterToolCall(f.context), {
    message: "AW post-tool check failed; result withheld by policy",
  });
  const stderr = log.mock.calls.map(call => call.arguments[0]).join("");
  assert.match(stderr, /cause=child_exit/);
  assert.doesNotMatch(stderr, /private-fixture/);
});

test("loss during native permission denies that protected call but keeps unrelated tools available", async t => {
  const scope = new Scope({});
  scope.handle = {};
  scope.invocationLimit = 8;
  scope.attached = true;
  const nativeFailure = Error("native permission failed");
  const agent = {
    abort: () => assert.fail("the attachment cannot cancel the native prompt"),
    subscribe: () => () => {},
    processEvents() {},
    async beforeToolCall({ toolCall }) {
      if (toolCall.name === "read") throw nativeFailure;
      scope.attached = false;
    },
  };
  const bridge = installSessionBridge(sessionFor(agent), process.cwd(), scope, {
    hooks: [
      { event: "tool.before", step: "audit", on_error: "report", budget_ms: 1000, step_tools: ["write"] },
      { event: "tool.after", step: "mask", on_error: "report", budget_ms: 1000, step_tools: ["bash"] },
    ],
    replacement_step: "mask",
  });
  t.after(() => bridge.dispose());
  scope.begin();
  const failure = Error("native model failure");
  const rejected = await bridge.model(() => ({ result: async () => { throw failure; } }))();
  await assert.rejects(rejected.result(), error => error === failure);
  await bridge.drain();
  scope.begin();
  const stream = await bridge.model(() => ({ result: () => ({
    stopReason: "toolUse",
    content: ["bash", "read", "write"].map(name => ({
      type: "toolCall", name,
      arguments: name === "read" ? { toJSON() { throw Error("unrelated arguments copied"); } } : {},
    })),
  }) }))();
  const [bash, read, write] = (await stream.result()).content;
  assert.equal((await agent.beforeToolCall({ toolCall: bash, args: {} })).block, true);
  await assert.rejects(agent.beforeToolCall({ toolCall: read, args: {} }), error => error === nativeFailure);
  const other = { toolCall: write, args: {} };
  assert.equal(await agent.beforeToolCall(other), undefined);
  await agent.afterToolCall(other);
  await bridge.drain();
  assert.equal(scope.failed, false);
});

test("an attached result policy binds the effective Pi arguments after native preparation", async t => {
  const scope = new Scope({});
  scope.handle = {};
  scope.attached = true;
  scope.invocationLimit = 8;
  const seen = [];
  scope.register = async (_id, name, args) => seen.push([name, args]);
  scope.validate = scope.finish = async () => {};
  scope.invoke = async (_hook, payload) => {
    seen.push([payload.tool_call.name, payload.tool_call.input]);
    return { code: 0, stdout: Buffer.from("{}") };
  };
  const agent = {
    subscribe: () => () => {},
    processEvents() {},
    beforeToolCall({ args }) { args.path = "staged"; },
  };
  const bridge = installSessionBridge(sessionFor(agent), process.cwd(), scope, {
    hooks: [{ event: "tool.after", step: "mask", on_error: "report", budget_ms: 1000 }],
    replacement_step: "mask",
  });
  t.after(() => bridge.dispose());
  scope.begin();
  const stream = await bridge.model(() => ({ result: () => ({
    stopReason: "toolUse", content: [{ type: "toolCall", name: "bash", arguments: { path: "original" } }],
  }) }))();
  const [toolCall] = (await stream.result()).content;
  toolCall.arguments.path = "normalized";
  const context = { toolCall, args: toolCall.arguments, result: { content: [] } };
  assert.equal(await agent.beforeToolCall(context), undefined);
  await agent.afterToolCall(context);
  assert.deepEqual(seen, [["bash", { path: "staged" }], ["bash", { path: "staged" }]]);
  await bridge.drain();
});
