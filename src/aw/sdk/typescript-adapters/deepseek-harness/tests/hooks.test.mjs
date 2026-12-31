import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { compactObservation, evaluate, installTools } from "../../../../crates/aw-adapter/native/deepseek-harness/hooks.mjs";
import { parseDirective } from "../../../../crates/aw-adapter/native/deepseek-harness/callback.mjs";
import { apply as applyPlugin } from "../../../../crates/aw-adapter/native/deepseek-harness/plugin.mjs";

test("compaction preserves the native transaction and only its owning turn", () => {
  const data = { compactionId: "op", sourceCommandId: "private", turn: null };
  assert.deepEqual(compactObservation("s", data), {
    seam: "compaction/start", session_id: "s", compaction: { id: "op", trigger: "manual" },
  });
  assert.deepEqual(compactObservation("s", { ...data, turn: 0 }), {
    seam: "compaction/start", session_id: "s", turn_id: "0",
    compaction: { id: "op", trigger: "automatic" },
  });
});

test("only an admitted replacement can change both matching bash texts", () => {
  const hook = { event: "tool.after", step: "mask", on_error: "withhold_result" };
  const original = { isError: false, content: [{ type: "text", text: "original" }],
    value: { kind: "foreground", stdout: { text: "original" }, cwd: "/work" } };
  const payload = { tool_call: { name: "bash" }, tool_response: original, aw_result_gate: true, nested: false };
  const parse = (reply, step = "mask") => parseDirective(Buffer.from(JSON.stringify(reply)), hook, payload, step);
  const replaced = structuredClone(original);
  replaced.content[0].text = "masked";
  assert.throws(() => parse({ aw_replacement: replaced }), /metadata/);
  replaced.value.stdout.text = "masked";
  assert.deepEqual(parse({ aw_replacement: replaced }).aw_replacement, replaced);
  assert.throws(() => parse({ aw_replacement: replaced }, "other"), /unauthorized/);
  replaced.value.cwd = "/";
  assert.throws(() => parse({ aw_replacement: replaced }), /metadata/);
  original.value.stdout.text = "different";
  assert.throws(() => parse({ aw_replacement: replaced }), /projection/);
  assert.throws(() => parse({ aw_withheld: true, value: "original" }), /invalid/);
});

test("strict faults drain the remaining steps and take precedence over their replacements", async () => {
  const seen = [];
  const hooks = ["first", "last"].map(step => ({ event: "tool.after", step, on_error: "withhold_result" }));
  const outcome = await evaluate({ hooks, invoke(hook) {
    seen.push(hook.step);
    if (hook.step === "first") throw Error("transport unavailable");
    return { aw_replacement: { content: [] } };
  } }, "tool.after", {});
  assert.deepEqual(seen, ["first", "last"]);
  assert.deepEqual(outcome, { aw_withheld: true });
});

test("output-only checks receive a bounded copy of large write arguments", async () => {
  for (const assurance of ["enforce", "best_effort"]) {
    const hooks = [{ event: "tool.after", step: "check", assurance, optional_tool_input: true }];
    const args = { content: "x".repeat(1024 * 1024) };
    const payload = { tool_call: { name: "write", input: args }, tool_response: { text: "written" } };
    let received;
    const outcome = await evaluate({ hooks, invoke(hook, frame) { received = frame; return {}; } },
      "tool.after", payload);
    assert.deepEqual(outcome, {});
    assert.deepEqual(received.tool_call.input, { aw_input_omitted: true });
    assert.deepEqual(received.tool_response, payload.tool_response);
    assert.equal(payload.tool_call.input.content.length, 1024 * 1024);
  }
});

test("a report-only observer failure preserves the approval step", async () => {
  const hooks = [
    { event: "tool.before", on_error: "report", step: "observe" },
    { event: "tool.before", on_error: "block", step: "ask", ask: true },
  ];
  const seen = [];
  const result = await evaluate({ hooks, invoke(hook) {
    seen.push(hook.step);
    if (!hook.ask) throw Error("observer unavailable");
    return {};
  } }, "tool.before", { raw_input_json: "{}" });
  assert.deepEqual(seen, ["observe", "ask"]);
  assert.deepEqual(result, {});
});

test("a Bridge cannot confirm readiness without a verified result registry", () => {
  assert.throws(() => installTools({}, () => {}, { resultGate: true }), /preloaded/);
});

test("the companion requires an exact frozen Bash call, absolute cwd and a single ACP reply", async () => {
  const { approvalBinding, createApprovals } = await import("../src/approvals.mjs");
  const handlers = new Map();
  let cwd = "relative";
  const session = { id: "session" };
  const binding = approvalBinding([{ event: "permission.request", step: "$aw.permission", event_tools: ["bash"] }], {});
  const companion = createApprovals("acp");
  const hooks = companion.install({
    approval: {},
    workingDirectory: { ensure: () => cwd, get: () => cwd },
    on(event, listener) { handlers.set(event, listener); return () => handlers.delete(event); },
  }, id => id === session.id ? binding : undefined);
  const signal = new AbortController().signal;
  const exec = { agent: { id: session.id, session }, callId: "original", token: {}, name: "bash", signal, arguments: Object.freeze({ command: "true" }) };
  const raw = '{ "command": "true" }';
  const note = () => handlers.get("session/event")(session, { type: "tool/call", data: { callId: exec.callId, name: exec.name, arguments: raw } });
  const record = { binding, payload: {} };
  await assert.rejects(hooks.prepare(exec, record), /call_unverified/);
  note();
  await assert.rejects(hooks.prepare(exec, record), /cwd_unverified/);
  binding.calls.clear();
  cwd = "/workspace";
  note();
  await hooks.prepare(exec, record);
  await hooks.decision(exec, { kind: "ask" });
  const params = { sessionId: session.id, toolCall: { toolCallId: exec.callId },
    _meta: { decision: "allow_always" },
    options: [{ kind: "allow_once", optionId: "native-grant", name: "Yes" },
      { kind: "reject_once", optionId: "native-deny", name: "No" },
      { kind: "allow_always", optionId: "persistent", name: "Always" }] };
  binding.decide = async (snapshot, reason) => {
    assert.equal(snapshot.raw_input_json, raw);
    assert.equal(reason, "Requested by Bash");
    return "allow_once";
  };
  const outcome = await handlers.get("approval/request")({ agent: exec.agent, callId: exec.callId, toolName: exec.name, reason: "Requested by Bash", signal }, async () => {
    assert.deepEqual((await companion.requestPermission(params, signal)).outcome, { outcome: "selected", optionId: "native-grant" });
    assert.deepEqual((await companion.requestPermission(params, signal)).outcome, { outcome: "cancelled" });
    return "allowed-once";
  });
  assert.equal(outcome, "allowed-once");
  assert.equal(hooks.guard(exec), undefined);
  assert.deepEqual((await companion.requestPermission(params, signal)).outcome, { outcome: "cancelled" });
  exec.arguments = Object.freeze({ command: "changed" });
  assert.match(hooks.guard(exec), /no longer covers/);
  hooks.dispose();
});

test("post-only replacement scopes checks and failures to the selected call", async () => {
  const handlers = new Map();
  const slot = { current: null };
  const ctx = {
    tools: { [Symbol.for("aw.deepseek.resultGate")]: slot, guard: () => () => {} },
    on(name, handler) { handlers.set(name, handler); return () => handlers.delete(name); },
  };
  const hook = { event: "tool.after", step: "mask", on_error: "report", replace_result: true,
    event_tools: ["native:deepseek-harness:*"], step_tools: ["bash"] };
  const seen = [];
  const binding = { hooks: [hook], replacement_step: "mask", invoke(step, payload) {
    seen.push(payload.tool_call.name);
    if (seen.length === 1) throw Error("fixture transport failure");
    if (seen.length === 2) return { block: true };
    if (seen.length === 3)
      return parseDirective(Buffer.from('{"aw_withheld":true}'), step, payload, "mask");
    return {};
  } };
  const dispose = installTools(ctx, () => binding, { resultGate: true, cooperative: true });
  const native = { isError: false, content: [{ type: "text", text: "fixture" }], value: "fixture" };
  const call = async name => {
    const exec = { token: Symbol(), name, callId: "call", agent: { id: "session" },
      arguments: { text: name === "write" ? "x".repeat(1024 * 1024) : "small" } };
    await handlers.get("tools/pre-execute")(exec, () => {});
    const result = await slot.current.after(exec, native);
    handlers.get("tools/result")(exec, result);
    return result;
  };
  try {
    for (let i = 0; i < 3; i++) {
      const result = await call("bash");
      assert.equal(result.isError, true);
      assert.equal(result.value, undefined);
      assert.equal(result.content[0].text, "AW withheld the tool result");
      assert.equal(await call("write"), native);
    }
    assert.equal(await call("bash"), native);
    assert.deepEqual(seen, ["bash", "bash", "bash", "bash"]);
  } finally { dispose(); }
});

test("a selected observer retains the full event order without inheriting an unrelated replacement", async () => {
  const hooks = [
    { event: "tool.after", step: "observe", on_error: "report", step_tools: ["write"] },
    { event: "tool.after", step: "mask", on_error: "report", replace_result: true, step_tools: ["bash"] },
  ];
  const seen = [];
  const outcome = await evaluate({ hooks, replacement_step: "mask", invoke(hook) {
    seen.push(hook.step);
    throw Error("fixture transport failure");
  } }, "tool.after", { tool_call: { name: "write" } });
  assert.deepEqual(seen, ["observe", "mask"]);
  assert.deepEqual(outcome, {});
});

test("shadow selection opens the event without extending a before denial", async () => {
  const calls = [];
  const binding = {
    hooks: [{ event: "tool.before", step: "guard", on_error: "block", step_tools: ["bash"],
      shadow: { event_tools: ["*"], step_tools: ["file_read"], only: false } }],
    async invoke(_, payload) { calls.push(payload.tool_call.name); throw Error("unavailable"); },
  };
  const check = name => evaluate(binding, "tool.before", { tool_call: { name } });
  assert.deepEqual(await check("other"), {});
  assert.deepEqual(await check("file_read"), {});
  assert.equal((await check("bash")).block, true);
  assert.deepEqual(calls, ["file_read", "bash"]);
});

test("diagnostics expose bounded failure categories and never change delivery", async t => {
  const log = t.mock.method(process.stderr, "write", () => true);
  const hook = { event: "tool.after", step: "mask", on_error: "report" };
  for (const [error, cause] of [
    [Error("callback_timeout"), "timeout"],
    [Error("native_input_limit"), "input_limit"],
    [Error("event_size_limit"), "input_limit"],
    [Error("invalid_replacement_slot"), "invalid_reply"],
    [new SyntaxError("private-fixture"), "invalid_json"],
    [Error("callback_exit_1 private-fixture"), "unknown"],
    [{ get message() { throw Error("private-fixture"); } }, "unknown"],
  ]) {
    const binding = { hooks: [hook], replacement_step: "mask", invoke() { throw error; } };
    assert.deepEqual(await evaluate(binding, hook.event, { tool_call: { name: "bash" } }), { aw_withheld: true });
    const line = log.mock.calls.at(-1).arguments[0];
    assert.ok(line.includes(`cause=${cause};`));
    assert.doesNotMatch(line, /private-fixture/);
  }
});

test("a lost attachment denies protected dispatch and lets an unrelated tool finish", async () => {
  const handlers = new Map();
  const slot = { current: null };
  let guard;
  const ctx = {
    tools: { [Symbol.for("aw.deepseek.resultGate")]: slot, guard(fn) { guard = fn; return () => {}; } },
    on(name, fn) { handlers.set(name, fn); return () => handlers.delete(name); },
  };
  let live = true;
  const binding = {
    available: () => live, replacement_step: "mask",
    hooks: [
      { event: "tool.before", step: "shadow", on_error: "block", step_tools: ["*"],
        shadow: { event_tools: ["*"], step_tools: ["write"], only: true } },
      { event: "tool.after", step: "mask", on_error: "report", step_tools: ["bash"] },
    ],
    invoke() { throw Error("attachment lost"); },
  };
  const dispose = installTools(ctx, () => binding, { cooperative: true, resultGate: true });
  const call = name => ({ token: Symbol(), callId: "id", name, agent: { id: "session" }, arguments: {} });
  const before = exec => handlers.get("tools/pre-execute")(exec, () => {});
  const result = { content: [{ type: "text", text: "unchecked" }] };
  try {
    const untouched = call("other");
    Object.defineProperty(untouched, "arguments", { get() { throw Error("unexpected argument access"); } });
    assert.equal(await before(untouched), undefined);
    assert.equal(guard(untouched), undefined);
    assert.equal(await slot.current.after(untouched, result), result);
    untouched.name = "bash";
    assert.match(guard(untouched), /identity/);
    assert.equal((await slot.current.after(untouched, result)).isError, true);
    const running = call("bash");
    await before(running);
    assert.equal(guard(running), undefined);
    live = false;
    assert.equal((await slot.current.after(running, result)).isError, true);
    const blocked = call("bash");
    assert.equal((await before(blocked)).kind, "deny");
    assert.match(guard(blocked), /unavailable/);
    const other = call("write");
    assert.equal(await before(other), undefined);
    assert.equal(guard(other), undefined);
    assert.equal(await slot.current.after(other, result), result);
  } finally { dispose(); }
});

test("execution and turn cancellation outrank hook failure actions and stop the event", async () => {
  for (const outer of [false, true]) for (const event of ["tool.before", "tool.after"])
    for (const on_error of ["report", event === "tool.before" ? "block" : "withhold_result"]) {
      const caller = new AbortController();
      const reason = Error("native cancellation");
      const seen = [];
      const binding = {
        signal: outer ? caller.signal : undefined,
        hooks: ["first", "second"].map(step => ({ event, on_error, step })),
        invoke(hook) {
          seen.push(hook.step);
          caller.abort(reason);
          throw Error("callback interrupted");
        },
      };
      const run = () => evaluate(binding, event, { tool_call: { name: "bash" } },
        outer ? undefined : caller.signal);
      await assert.rejects(run, error => error === reason);
      await assert.rejects(run, error => error === reason);
      assert.deepEqual(seen, ["first"]);
    }
});

test("a turn cancelled during a successful before callback never enters the next listener", async () => {
  const handlers = new Map();
  const caller = new AbortController();
  const ctx = {
    tools: { guard: () => () => {} },
    on(name, fn) { handlers.set(name, fn); return () => handlers.delete(name); },
  };
  const dispose = installTools(ctx, () => ({
    signal: caller.signal,
    hooks: [{ event: "tool.before", on_error: "report", step: "observe" }],
    invoke() { caller.abort(Error("turn ended")); return {}; },
  }), { cooperative: true });
  try {
    const exec = { token: Symbol(), name: "bash", callId: "call", agent: { id: "session" }, arguments: {} };
    await assert.rejects(handlers.get("tools/pre-execute")(exec, () => assert.fail("continued after cancellation")),
      error => error === caller.signal.reason);
  } finally { dispose(); }
});

test("the final gate preserves canonical cancellation without invoking a Provider", async t => {
  const root = await mkdtemp(join(tmpdir(), "aw-final-gate-"));
  const gateKey = Symbol.for("aw.deepseek.finalGate");
  const patchedKey = Symbol.for("aw.deepseek.finalPatched");
  let disposePlugin;
  t.after(async () => {
    await disposePlugin?.();
    delete globalThis[gateKey];
    delete globalThis[patchedKey];
    delete process.env.AW_NATIVE_CONFIG;
    await rm(root, { recursive: true, force: true });
  });
  const config = {
    executable: join(root, "missing-provider"), binding: "binding",
    ready_path: join(root, "ready"), ready_token: "token", result_gate: false,
    hooks: [{ event: "security.violation", step: "final", on_error: "block", budget_ms: 1000 }],
  };
  await writeFile(join(root, "config.json"), JSON.stringify(config));
  process.env.AW_NATIVE_CONFIG = join(root, "config.json");
  globalThis[patchedKey] = true;
  const handlers = new Map();
  const ctx = {
    tools: { guard: () => () => {} },
    on(event, fn) {
      const callbacks = handlers.get(event) ?? [];
      callbacks.push(fn);
      handlers.set(event, callbacks);
      return () => {};
    },
    effect(fn) { disposePlugin = fn(); }, provide() {},
  };
  applyPlugin(ctx);
  const caller = new AbortController();
  const exec = { token: {}, agent: { id: "session" }, name: "bash", callId: "call", signal: caller.signal };
  for (const fn of handlers.get("tools/pre-execute"))
    await fn(exec, async () => ({ kind: "allow" }));
  const cancelled = {
    isError: true,
    error: { message: "tool call aborted", info: { name: "AbortError", code: "ABORTED" } },
    content: [{ type: "text", text: "Error: tool call aborted" }],
  };
  caller.abort(Error("native cancellation"));
  for (const fn of handlers.get("tools/result")) fn(exec, cancelled);
  assert.equal(await globalThis[gateKey](exec, cancelled), cancelled);

  const expectWithheld = async candidate => {
    const otherCaller = new AbortController();
    const otherExec = { ...exec, token: {}, signal: otherCaller.signal };
    for (const fn of handlers.get("tools/pre-execute"))
      await fn(otherExec, async () => ({ kind: "allow" }));
    otherCaller.abort(Error("native cancellation"));
    for (const fn of handlers.get("tools/result")) fn(otherExec, candidate);
    const withheld = await globalThis[gateKey](otherExec, candidate);
    assert.equal(withheld.error.message, "AW final result security check failed");
    assert.doesNotMatch(JSON.stringify(withheld), /unchecked/);
  };

  const variants = [
    { ...cancelled, content: [{ type: "text", text: "unchecked" }] },
    { ...cancelled, additionalContexts: { secret: "unchecked context" } },
    { ...cancelled, error: { ...cancelled.error, additionalContexts: { secret: "unchecked" } } },
    { ...cancelled, error: { ...cancelled.error, info: { ...cancelled.error.info,
      additionalContexts: { secret: "unchecked" } } } },
    { ...cancelled, content: [{ ...cancelled.content[0], additionalContexts: { secret: "unchecked" } }] },
  ];
  variants.push({
    isError: true,
    error: { message: "tool call aborted before dispatch",
      info: { name: "AbortError", code: "ABORTED_BEFORE_DISPATCH" } },
    content: [{ type: "text", text: "Error: tool call aborted before dispatch" }],
    additionalContexts: { secret: "unchecked context" },
  });
  for (const variant of variants) await expectWithheld(variant);
});
