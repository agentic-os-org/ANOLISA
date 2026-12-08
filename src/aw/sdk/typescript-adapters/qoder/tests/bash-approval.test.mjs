import test from "node:test";
import { mkdtempSync, mkdirSync, renameSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { checkNativeApprovalInput } from "../../../typescript/src/client.mjs";
import { verifyHookEnvironment } from "../../../../crates/aw-adapter/native/qoder-sdk/callback.mjs";
import assert from "node:assert/strict";
import { closeQueries, queryIterator } from "../src/query.mjs";
import { bashApprovals, bashSnapshot } from "../src/bash-approval.mjs";

const logical = '{"command":"echo 9007199254740993","timeout":1000.5}';
const cwd = process.cwd();
const ready = () => Promise.withResolvers();
function fixture(run, authorize, cwd = process.cwd()) {
  const controller = new AbortController();
  const events = [];
  const task = {
    routes: { hooks: [{ event: "tool.before", step: "check" },
      { event: "permission.request", step: "$aw.permission", event_tools: ["native:qoder-sdk:*"] }] },
    binding: { instance_id: "instance" },
    async invokeSemantic(hook, payload, signal, verify) {
      events.push(payload);
      await run?.(hook, signal);
      verify();
      return { code: 0, stdout: Buffer.alloc(0) };
    },
    async call() { if (this.disconnected) throw Error("scope closed"); },
  };
  const gates = bashApprovals(task, cwd, controller.signal, authorize);
  const frame = event => gates.record({ type: "stream_event", parent_tool_use_id: null, session_id: "s",
    event: { index: 0, ...event } });
  function produce(raw = logical) {
    frame({ type: "content_block_start", content_block: { type: "tool_use", id: "call", name: "Bash" } });
    frame({ type: "content_block_delta", delta: { type: "input_json_delta", partial_json: raw } });
  }
  const end = () => frame({ type: "content_block_stop" });
  const input = JSON.parse(logical);
  const before = () => gates.before({ hook_event_name: "PreToolUse", tool_name: "Bash", tool_input: input,
    session_id: "s", tool_use_id: "call", permission_mode: "default", cwd }, "call", controller);
  const permission = () => gates.permission("Bash", input, { toolUseID: "call", signal: controller.signal });
  return { produce, end, before, permission, events, controller, input, task };
}

test("producer numeric tokens and duplicate Bash keys are checked before presentation", async () => {
  for (const token of ["1000.5", "1e+3", "0.50", "9007199254740991", "1000.1000000000000227373675443232059478759765625"])
    assert.equal(bashSnapshot(`{"timeout":${token},"command":"echo"}`, { timeout: Number(token), command: "echo" }).timeout, Number(token));
  for (const raw of ['{"command":"echo","timeout":9007199254740993}',
    '{"command":"echo","timeout":1234.5678901234567890123}', '{"command":"echo","timeout":0.1}',
    '{"command":"echo","command":"changed"}', '{"command":"echo","run_in_background":true}']) {
    const f = fixture();
    f.produce(raw); f.end();
    assert.equal((await f.before()).hookSpecificOutput.permissionDecision, "deny");
    assert.equal((await f.permission()).behavior, "deny");
    assert.equal(f.events.length, 0);
  }
});

test("a callback arriving before block_stop waits for its own producer", async () => {
  const f = fixture();
  f.produce();
  const wait = f.before();
  assert.equal(f.events.length, 0);
  f.end();
  assert.deepEqual(await wait, {});
  assert.equal((await f.permission()).behavior, "allow");
  assert.equal((await f.permission()).behavior, "deny");
  assert.deepEqual(f.events.map(e => e.raw_input_json), [logical, logical]);
});

test("concurrent Queries isolate identical native call IDs and discard a late grant", async () => {
  const entered = ready(), release = ready();
  const a = fixture(async hook => {
    if (hook.event === "permission.request") { entered.resolve(); await release.promise; }
  }), b = fixture();
  for (const f of [a,b]) { f.produce(); f.end(); await f.before(); }
  const held = a.permission();
  await entered.promise;
  a.controller.abort();
  assert.equal((await b.permission()).behavior, "allow");
  release.resolve();
  assert.equal((await held).behavior, "deny");
  assert.equal((await b.permission()).behavior, "deny");
});

test("parameter mutation and scope loss during the native wait refuse publication", async () => {
  for (const change of ["input", "disconnect"]) {
    const entered = ready(), release = ready();
    const f = fixture(undefined, async () => { entered.resolve(); await release.promise; return { behavior: "allow" }; });
    f.produce(); f.end(); await f.before();
    const held = f.permission();
    await entered.promise;
    if (change === "input") f.input.timeout = 1;
    if (change === "disconnect") f.task.disconnected = true;
    release.resolve();
    assert.equal((await held).behavior, "deny");
  }
});

test("a second Bash call lacks a verified shell cwd in the same Worker", async () => {
  const task = { routes: { hooks: [] } }, ctl = new AbortController();
  const gate = bashApprovals(task, cwd, ctl.signal);
  for (const id of ["first", "second"]) {
    const frame = event => gate.record({ type: "stream_event", session_id: "s", event: { index: 0, ...event } });
    frame({ type: "content_block_start", content_block: { type: "tool_use", name: "Bash", id } });
    frame({ type: "content_block_delta", delta: { type: "input_json_delta", partial_json: '{"command":"pwd"}' } });
    frame({ type: "content_block_stop" });
    const output = await gate.before({ tool_name: "Bash", tool_use_id: id, tool_input: { command: "pwd" },
      session_id: "s", cwd, hook_event_name: "PreToolUse", permission_mode: "default" }, id, ctl);
    if (id === "first") assert.deepEqual(output, {});
    else assert.equal(output.hookSpecificOutput.permissionDecision, "deny");
  }
});

test("disabled Hooks and alternate directory or PTY launches fail admission", () => {
  assert.throws(() => verifyHookEnvironment({ QODER_HEADLESS_FAST_HOOKS: " YES " }), /disables native hooks/);
  for (const input of [{ dir_path: "child" }, { pty: true }, { run_in_background: true }])
    assert.throws(() => bashSnapshot(JSON.stringify({ command: "pwd", ...input }), { command: "pwd", ...input }));
});

test("replacing the directory during either approval denies the held call", async t => {
  for (const event of ["tool.before", "permission.request"]) {
    const root = mkdtempSync(join(tmpdir(), "aw-bash-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const path = join(root, "query");
    mkdirSync(path);
    const f = fixture(hook => {
      if (hook.event !== event) return;
      renameSync(path, join(root, "old"));
      mkdirSync(path);
    }, undefined, path);
    f.produce();
    f.end();
    const result = await f.before();
    if (event === "tool.before") assert.equal(result.hookSpecificOutput.permissionDecision, "deny");
    else assert.deepEqual(result, {});
    assert.equal((await f.permission()).behavior, "deny");
  }
});

test("only the exact native large integer reaches Service on both routes", async () => {
  const token = "1000000000000000128";
  const raw = logical.replace("1000.5", token);
  const f = fixture();
  f.input.timeout = Number(token);
  assert.notEqual(String(f.input.timeout), token);
  assert.throws(() => checkNativeApprovalInput(raw, f.input));
  assert.throws(() => bashSnapshot(JSON.stringify(f.input), f.input));
  f.produce(raw);
  f.end();
  assert.deepEqual(await f.before(), {});
  assert.equal((await f.permission()).behavior, "allow");
  assert.deepEqual(f.events.map(event => JSON.stringify(event.tool_input)), [raw, raw]);
});

test("iterator return and throw drain stopTask before native transport cleanup", async () => {
  for (const method of ["return", "throw"]) {
    const stopped = ready();
    let closed = false;
    async function* native() {
      try { yield "background"; }
      finally { closed = true; }
    }
    const iterator = queryIterator(native(), () => stopped.promise);
    await iterator.next();
    const done = iterator[method](new Error("caller cancelled"));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(closed, false);
    stopped.resolve();
    if (method === "throw") await assert.rejects(done, /caller cancelled/);
    else await done;
    assert.equal(closed, true);
  }
});

test("a Query holding an unconfirmed stop prevents Instance teardown", async () => {
  const pending = new Set([async () => { throw Error("stop unconfirmed"); }]);
  await assert.rejects(closeQueries(pending, { close: () => assert.fail("Scope lost") }), /stop unconfirmed/);
});
