import assert from "node:assert/strict";
import test from "node:test";
import { compactObservation, evaluate, installTools } from "../../../../crates/aw-adapter/native/deepseek-harness/hooks.mjs";
import { parseDirective } from "../../../../crates/aw-adapter/native/deepseek-harness/callback.mjs";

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
