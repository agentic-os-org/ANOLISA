import assert from "node:assert/strict";
import { Readable } from "node:stream";
import test from "node:test";
import { diagnostics } from "../src/transport.mjs";
import { allowed, decodeJSON, decodeNativeFrame, directCatalog, frameLimit, frameLines, frames, verifyInventory, verifyLiveInventory } from "../src/codex-worker-rpc.mjs";

const cwd = "/workspace", provider = "gateway", aw = "/opt/aw";
const threads = new Set(["fresh"]);
const admits = (method, params) => allowed({ id: 7, method, params }, cwd, provider, threads);

test("the fixed-thread contract accepts fresh local threads and text-only turns", () => {
  assert.ok(admits("thread/start", { cwd, modelProvider: provider, config: { model_context_window: 1000 } }));
  assert.ok(admits("turn/start", { threadId: "fresh", input: [{ type: "text", text: "hello", text_elements: [] }] }));
  assert.ok(admits("turn/interrupt", { threadId: "fresh", turnId: "current" }));
  for (const params of [
    { cwd: "/" }, { modelProvider: "external" }, { dynamicTools: [] }, { config: { hooks: {} } },
    { config: { features: {} } }, { config: { model_context_window: true } },
    { config: { model_reasoning_effort: "other" } }, { config: null }, { approvalPolicy: "never" },
  ]) assert.equal(admits("thread/start", params), false);
  for (const method of ["thread/resume", "thread/fork", "hooks/list", "config/read", "config/value/write"])
    assert.equal(admits(method, {}), false);
  for (const params of [
    { threadId: "old", input: [] }, { threadId: "fresh", input: [{ type: "image" }] },
    { threadId: "fresh", cwd, input: [] }, { threadId: "fresh", input: [{ type: "text", text: "", text_elements: [{}] }] },
  ]) assert.equal(admits("turn/start", params), false);
});

test("live inventory verifies trust, Code Mode, exclusive final decisions and provider", () => {
  const pre = { eventName: "preToolUse", handlerType: "command", command: "'/opt/aw' codex-hook --event tool.before",
    enabled: true, async: false, timeoutSec: 60, matcher: ".*", trustStatus: "trusted" };
  const post = { ...pre, eventName: "postToolUse", command: "'/opt/aw' codex-hook --event tool.after" };
  const routes = { events: { "tool.before": {}, "tool.after": { replacement_step: "final" } }, require_final_input: true };
  const isolated = { inherit: "none" };
  function verify(hooks = [pre, post], features = {}, model_provider = provider, errors = [], shell = isolated, direct = true) {
    verifyInventory(routes, { data: [{ cwd, errors, hooks }] }, { config: { features, model_provider, shell_environment_policy: shell } }, cwd, provider, aw, direct);
  }
  verify();
  for (const changed of [{ trustStatus: "untrusted" }, { async: true }, { matcher: "only" },
      { timeoutSec: 5 }, { enabled: false }, { command: "different" }])
    assert.throws(() => verify([pre, { ...post, ...changed }]));
  assert.throws(() => verify([pre, post, { ...post, handlerType: "mcpTool" }]));
  assert.throws(() => verify([pre, post, { ...pre, command: "peer" }]));
  assert.throws(() => verify([pre, post, post]));
  for (const features of [{ code_mode: true }, { hooks: false }, { codex_hooks: false }, { code_mode: "false" }])
    assert.throws(() => verify(undefined, features));
  assert.throws(() => verify(undefined, {}, "other"));
  assert.throws(() => verify(undefined, {}, provider, ["invalid"]));
  routes.events["tool.after"] = { steps: { record: "withhold_result" } };
  verify();
  assert.throws(() => verify([pre, post, { ...post, command: "peer" }]));
  assert.throws(() => verify(undefined, { code_mode_only: true }));
  assert.throws(() => verify(undefined, {}, provider, [], isolated, false));
  for (const shell of [{}, { inherit: "all" }, { ...isolated, experimental_use_profile: true },
    { ...isolated, set: { aw_codex_config: "value" } }])
    assert.throws(() => verify(undefined, {}, provider, [], shell));
  routes.require_final_input = false;
  verify([pre, post, { ...pre, command: "peer" }]);
});

test("verify the loaded thread before a turn and fence earlier policy revisions", async () => {
  const hook = { eventName: "preToolUse", handlerType: "command", command: "'/opt/aw' codex-hook --event tool.before",
    enabled: true, async: false, timeoutSec: 60, matcher: ".*", trustStatus: "trusted" };
  const routes = { events: { "tool.before": {} }, policy_revision: "r1" };
  const options = { cwd, provider, aw };
  const seen = [];
  const query = async (method, params) => {
    if (method === "config/read") return { config: { model_provider: provider, shell_environment_policy: { inherit: "none" } } };
    seen.push(params);
    return { data: [{ cwd, errors: [], hooks: params.threadId ? [] : [hook] }] };
  };
  await verifyLiveInventory(query, routes, options);
  await assert.rejects(verifyLiveInventory(query, routes, options, "fresh", "r1"), /hook_invalid/);
  await assert.rejects(verifyLiveInventory(query, routes, options, "fresh", "previous"), /policy change/);
  assert.deepEqual(seen, [{ cwds: [cwd] }, { threadId: "fresh" }]);
});

test("checked callback JSON preserves exact numbers and UTF-8", () => {
  const read = value => decodeJSON(Buffer.from(value));
  assert.deepEqual(read('[9007199254740991,-1.25e1,"文"]'), [Number.MAX_SAFE_INTEGER, -12.5, "文"]);
  for (const token of ["9007199254740992", "-9223372036854775808", "18446744073709551615",
    "1.0000000000000001", "1e-400", "1e400"])
    assert.throws(() => read(`{"tool_input":{"n":${token}}}`), /Unrepresentable/);
  assert.throws(() => decodeJSON(Buffer.from([34, 255, 34])));
});

test("a static direct catalog covers model selection and native fallback", () => {
  assert.equal(directCatalog({ models: [{ tool_mode: "direct" }, {}] }), true);
  for (const models of [[], [null], [{ tool_mode: "code_mode" }], [{}, { tool_mode: "code_mode_only" }]])
    assert.equal(directCatalog({ models }), false);
});

test("stdio framing bounds unterminated and split UTF-8 frames", async () => {
  const read = async chunks => Array.fromAsync(frames(Readable.from(chunks)));
  assert.deepEqual(await read([Buffer.from('{"id":'), Buffer.from('1}\n{}\n')]), [{ id: 1 }, {}]);
  await assert.rejects(read([Buffer.alloc(frameLimit), Buffer.from("x")]), /limit/);
  await assert.rejects(read([Buffer.from("{}")]), /Incomplete/);
  await assert.rejects(read([Buffer.from([34, 255, 34, 10])]));
});

test("native notification lines preserve opaque JSON and validate the RPC envelope", async () => {
  const bytes = Buffer.from(' {"method":"item/completed", "params":{"id":9223372036854775807,"text":"文"}}\r\n');
  const split = bytes.indexOf(Buffer.from("文")) + 1;
  const [line] = await Array.fromAsync(frameLines(Readable.from([bytes.subarray(0, split), bytes.subarray(split)])));
  assert.equal(decodeNativeFrame(line).method, "item/completed");
  assert.deepEqual(line, bytes);
  for (const json of ['{"id":9223372036854775807}', '{"id":1.0000000000000001}',
    '{"method":42}', '{}', '[]', '{"method":"item/completed","params":}'])
    assert.throws(() => decodeNativeFrame(Buffer.from(json)));
  assert.throws(() => decodeNativeFrame(Buffer.from([123, 34, 255, 34, 58, 49, 125])));
});

test("worker initializes one stdio child and refuses native approval requests", { timeout: 10000 }, async t => {
  const { mkdtemp, writeFile, readFile, rm, stat } = await import("node:fs/promises");
  const { createHash } = await import("node:crypto");
  const { PassThrough } = await import("node:stream");
  const { startCodexWorker } = await import("../src/codex-worker.mjs");
  const root = await mkdtemp("/tmp/aw-codex-fixture-");
  t.after(() => rm(root, { recursive: true, force: true }));
  const configFile = root + "/aw.yaml", descriptorFile = root + "/descriptor", executable = root + "/app";
  await writeFile(configFile, "fixture", { mode: 0o600 });
  await writeFile(root + "/models.json", JSON.stringify({ models: [{ tool_mode: "direct" }] }));
  await writeFile(descriptorFile, JSON.stringify({
    version: "aw-deployment/v1alpha1", configuration_sha256: createHash("sha256").update("fixture").digest("hex"),
    target: "local", profile: { adapter: "codex", version: "0.166.0", entrypoint: "gateway-worker" },
    endpoint: root + "/service.sock", wait_for_input_submit: false, availability: "required",
  }), { mode: 0o600 });
  await writeFile(executable, `#!/usr/bin/env node
const fs = require('node:fs');
const helper = require('node:child_process').spawn(process.execPath, ['-e',
  "process.on('SIGTERM', () => {}); process.send('ready'); setInterval(() => {}, 1000)"],
  {stdio:['ignore','ignore','ignore','ipc']});
helper.on('message', () => fs.writeFileSync('descendant', String(helper.pid)));
const write = frame => console.log(JSON.stringify(frame));
const lines = require('node:readline').createInterface({input:process.stdin});
lines.on('line', line => {
  const frame = JSON.parse(line);
  if (frame.method === 'initialize') {
    fs.writeFileSync('child', JSON.stringify({pid:process.pid, socket:process.env.AW_CODEX_CONFIG.slice(5),
      remote: process.env.CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED, argv:process.argv.slice(2)}));
    write({id:frame.id, result:{userAgent:'client/0.166.0 (fixture)'}});
  } else if (frame.method === 'initialized') {
    write({id:'approval', method:'item/commandExecution/requestApproval', params:{}});
  } else if (frame.method === 'thread/start') {
    const reject = () => write({id:frame.id, error:{code:-32602, message:'fixture rejects threads'}});
    if (frame.id < 100 || fs.existsSync('release')) reject();
    else {
      // Keep the first native start pending until the relay rejects request 129.
      const timer = setInterval(() => {
        if (fs.existsSync('release')) { clearInterval(timer); reject(); }
      }, 10);
    }
  } else if (frame.id === 'approval') write({method:'fixture/rejected',params:frame.error});
});
`, { mode: 0o700 });
  const input = new PassThrough(), output = new PassThrough();
  const worker = await startCodexWorker({
    cwd: root, port: 3123, gateway: { provider, name: "Fixture", envKey: "LOCAL_GATEWAY_KEY" },
    configFile, descriptorFile, executable, awExecutable: executable, input, output, attachTimeoutMs: 100,
    modelCatalogFile: root + "/models.json",
  });
  t.after(() => worker.close());
  const replies = frames(output);
  t.after(() => output.destroy());
  input.write('{"id":1,"method":"initialize","params":{"clientInfo":{"name":"client","version":"1"}}}\n');
  const first = (await replies.next()).value, second = (await replies.next()).value;
  const rejected = [first, second].find(f => f.method === "fixture/rejected");
  assert.equal(rejected.params.code, -32601);
  assert.ok([first, second].some(f => f.id === 1 && f.result.userAgent));
  const child = JSON.parse(await readFile(root + "/child"));
  assert.equal(child.remote, "1");
  assert.ok(child.argv.includes('model_provider="gateway"'));
  assert.ok(child.argv.includes('model_providers.gateway.base_url="http://127.0.0.1:3123/v1"'));
  assert.equal((await stat(child.socket)).mode & 0o777, 0o600);
  input.write('{"id":"wrong","method":"thread/start","params":{}}\n');
  assert.equal((await replies.next()).value.error.code, -32602);
  input.write('{"id":2,"method":"thread/start","params":{}}\n');
  assert.ok((await replies.next()).value.error);
  for (let id = 100; id <= 228; id++) input.write(JSON.stringify({ id, method: "thread/start" }) + "\n");
  const limited = (await replies.next()).value;
  assert.equal(limited.id, 228);
  assert.equal(limited.error.message, "Outside AW fixed-thread contract");
  await writeFile(root + "/release", "");
  for (let i = 0; i < 128; i++) assert.ok((await replies.next()).value.error);
  const descendant = Number(await readFile(root + "/descendant", "utf8"));
  await worker.close();
  await worker.done;
  await assert.rejects(stat(child.socket), { code: "ENOENT" });
  for (const pid of [child.pid, descendant, -child.pid])
    assert.throws(() => process.kill(pid, 0), { code: "ESRCH" });
});

test("native approval requires the same gateway item, checked cwd and one PreToolUse", async () => {
  const { approvalGate } = await import("../src/codex-worker-approval.mjs");
  const events = [];
  const task = {
    routes: { events: { "tool.before": {}, "permission.request": {} },
      hooks: [{ event: "tool.before" }, { event: "permission.request" }] },
    async invokeSemantic(hook) {
      events.push(hook.event);
      return { code: 0, approvalDecision: "allow_once" };
    },
  };
  const thread = { turnId: "turn", active: true, admission: { task }, calls: new Map(), abort: new AbortController() };
  const gate = approvalGate(new Map([["thread", thread]]), "/workspace");
  const item = { type: "function_call", name: "exec_command", arguments: '{"cmd": "pwd"}' };
  const hook = { hook_event_name: "PreToolUse", session_id: "thread", turn_id: "turn", tool_name: "Bash", tool_input: { command: "pwd" },
    cwd: "/workspace" };
  const method = "item/commandExecution/requestApproval";
  const params = { threadId: "thread", turnId: "turn", kind: "command", environmentId: "local",
    command: "/bin/bash -lc pwd", availableDecisions: ["accept"], cwd: "/workspace" };
  for (const [id, change] of [["missing", { cwd: undefined }], ["changed", { tool_input: { command: "ls" } }]]) {
    await gate.gateToolCall("thread", "turn", { ...item, call_id: id });
    await assert.rejects(gate.preTool({ ...hook, tool_use_id: id, ...change }));
    await assert.rejects(gate.permission(method, { ...params, itemId: id }));
  }
  await gate.gateToolCall("thread", "turn", { ...item, call_id: "ok" });
  await gate.preTool({ ...hook, tool_use_id: "ok" });
  await assert.rejects(gate.permission(method, { ...params, itemId: "ok", cwd: undefined }));
  await assert.rejects(gate.permission(method, { ...params, itemId: "ok" }));
  assert.deepEqual(events, ["tool.before", "tool.before", "tool.before"]);

  events.length = 0;
  task.routes.hooks[0].step = "$aw.observe";
  task.invokeSemantic = async (_route, payload) => {
    events.push(payload.hook_event_name);
    return { code: 0, approvalDecision: "allow_once" };
  };
  await gate.gateToolCall("thread", "turn", { ...item, call_id: "native" });
  assert.deepEqual(events, []);
  await assert.rejects(gate.permission(method, { ...params, itemId: "native" }));
  await gate.preTool({ ...hook, tool_use_id: "native" });
  assert.equal(await gate.permission(method, { ...params, itemId: "native" }), "accept");
  assert.deepEqual(events, ["PreToolUse", "RequestApproval"]);
});

test("interactive tool selection preserves native identity checks for shadow and unrelated calls", async () => {
  const { approvalGate } = await import("../src/codex-worker-approval.mjs");
  const calls = [];
  const hook = { event: "tool.before", step_tools: ["apply_patch"], shadow: { step_tools: ["native:codex:Bash"] } };
  const task = {
    routes: { events: { "tool.before": {} }, hooks: [hook] },
    async invokeSemantic(route) { calls.push(route); return { code: 2 }; },
  };
  const thread = { turnId: "turn", active: true, admission: { task }, calls: new Map(), abort: new AbortController() };
  const gate = approvalGate(new Map([["thread", thread]]), "/workspace");
  const item = { type: "function_call", name: "exec_command", arguments: '{"cmd":"pwd"}' };
  await gate.gateToolCall("thread", "turn", { ...item, call_id: "shadow" });
  delete hook.shadow;
  await gate.gateToolCall("thread", "turn", { ...item, call_id: "unrelated" });
  assert.deepEqual(calls, [hook]);
  await assert.rejects(gate.preTool({ hook_event_name: "PreToolUse", session_id: "thread", turn_id: "turn",
    tool_use_id: "unrelated", tool_name: "Bash", tool_input: { command: "ls" }, cwd: "/workspace" }));
});

test("an early gateway item waits for the worker turn and retains its original input", async () => {
  const { approvalGate } = await import("../src/codex-worker-approval.mjs");
  const task = {
    routes: { events: { "tool.before": {} }, hooks: [{ event: "tool.before" }] },
    async invokeSemantic() { return { code: 0 }; },
  };
  const thread = { active: true, admission: { task }, calls: new Map(),
    abort: new AbortController(), started: new EventTarget() };
  const gate = approvalGate(new Map([["thread", thread]]), "/workspace");
  const item = { type: "function_call", name: "exec_command", call_id: "first", arguments: '{"cmd":"pwd"}' };
  const first = gate.gateToolCall("thread", "turn", item);
  const stale = assert.rejects(gate.gateToolCall("thread", "other", item));
  item.arguments = '{"cmd":"ls"}';
  assert.equal(thread.calls.size, 0);
  thread.turnId = "turn";
  thread.started.dispatchEvent(new Event("started"));
  assert.equal((await first).arguments, '{"cmd":"pwd"}');
  await stale;

  thread.turnId = undefined;
  const cancelled = assert.rejects(gate.gateToolCall("thread", "next", { ...item, call_id: "next" }));
  thread.abort.abort();
  await cancelled;
  assert.equal(thread.calls.has("next"), false);
});

test("unrepresentable tool events preserve observation gaps, selected checks and approvals", async t => {
  const { checkUnrepresentableTool } = await import("../src/codex-worker.mjs");
  const log = t.mock.method(diagnostics, "write", () => true);
  const shadow = { event_tools: ["*"], step_tools: ["native:codex:read"], only: false };
  const hooks = [{ step_tools: ["write"], shadow }];
  checkUnrepresentableTool(hooks, "other");
  assert.equal(log.mock.callCount(), 0);
  checkUnrepresentableTool(hooks, "read");
  checkUnrepresentableTool([{ shadow: { ...shadow, only: true } }], "read");
  assert.equal(log.mock.callCount(), 2);
  assert.match(log.mock.calls[0].arguments[0], /shadow evaluation skipped/);
  checkUnrepresentableTool([{ step: "$aw.observe" }], "read");
  assert.match(log.mock.calls[2].arguments[0], /observation skipped/);
  assert.throws(() => checkUnrepresentableTool(hooks, "write"), /Unrepresentable/);
  assert.throws(() => checkUnrepresentableTool([], "read", true), /Unrepresentable/);
});

test("final delivery preserves each writer's tool and assurance in either order", async () => {
  const { protectsResults } = await import("../src/codex-worker-rpc.mjs");
  const { acceptsToolReply, protectsResult } = await import("../src/source-helpers.mjs");
  const { toolRoutes } = await import("../src/source-profile.mjs");
  const event = "tool.after";
  const capabilities = { adapter: "sdk", events: { [event]: ["observe", "replace_result"] } };
  for (const strictFirst of [true, false]) {
    const last = strictFirst ? "compress" : "mask";
    function hooks(adapter) {
      const common = { event, on_error: "report", budget_ms: 5000, event_tools: ["*"] };
      const mask = { ...common, step: "mask", step_tools: [`native:${adapter}:Bash`] };
      const compress = { ...common, step: "compress", step_tools: [`native:${adapter}:Read`], assurance: "best_effort" };
      const [first, final] = strictFirst ? [mask, compress] : [compress, mask];
      return [
        { ...first, replace_result: false, protects_result: strictFirst },
        { ...final, replace_result: true, delivery_tools: [...first.step_tools, ...final.step_tools] },
      ];
    }
    const routes = {
      events: { [event]: { replacement_step: last, steps: { mask: "report", compress: "report" } } },
      hooks: hooks("codex"),
    };
    assert.equal(protectsResults(routes), true);
    const compiled = toolRoutes(capabilities, { hooks: hooks("sdk") }, [event]);
    for (const name of ["Bash", "Read", "Other"]) {
      assert.equal(routes.hooks.some(h => protectsResult(h, name, "codex", last)), name === "Bash");
      assert.equal(acceptsToolReply(routes.hooks[1], name, "codex"), name !== "Other");
      assert.equal(compiled.strict(name), name === "Bash");
      assert.equal(compiled.after(name), name !== "Other");
    }
  }
});
