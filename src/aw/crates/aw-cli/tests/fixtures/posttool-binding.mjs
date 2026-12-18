// Exercise the real CLI failure boundary. An empty successful reply means pass-through.
import assert from "node:assert/strict";
import { installSessionBridge } from "../../../aw-adapter/native/pi/bridge.mjs";
import { transport } from "../../../aw-adapter/native/deepseek-harness/callback.mjs";
import { installTools, validatePolicy } from "../../../aw-adapter/native/deepseek-harness/hooks.mjs";

const [executable, binding] = process.argv.slice(2);
const result = () => ({ content: [{ type: "text", text: "unchecked fixture result" }] });

async function pi(config) {
  const agent = { subscribe: () => () => {}, async processEvents() {} };
  const session = {
    agent,
    sessionManager: { getSessionId: () => "session" },
    extensionRunner: { createContext: () => ({ cwd: process.cwd() }) },
  };
  const bridge = installSessionBridge(session, process.cwd(), null, config);
  async function call(name) {
    const ctx = { toolCall: { id: name, name }, args: {}, result: result(), isError: false };
    await agent.beforeToolCall(ctx);
    return (await agent.afterToolCall(ctx)) ?? ctx.result;
  }
  try {
    await assert.rejects(call("bash"), /result withheld by policy/);
    assert.deepEqual(await call("read"), result());
  } finally {
    bridge.dispose();
  }
}

async function deepseek(config) {
  validatePolicy(config);
  const callback = transport(config);
  const listeners = {};
  const gate = { current: null };
  const ctx = {
    tools: { [Symbol.for("aw.deepseek.resultGate")]: gate, guard: () => () => {} },
    on(name, fn) { listeners[name] = fn; return () => {}; },
  };
  const dispose = installTools(ctx, () => ({ ...config, invoke: callback.invoke }), { resultGate: true });
  async function call(name) {
    const exec = { name, token: {}, agent: { id: "session" }, callId: name, arguments: {} };
    await listeners["tools/pre-execute"](exec, async () => ({ kind: "allow" }));
    return gate.current.after(exec, result());
  }
  try {
    const rejected = await call("bash");
    assert.equal(rejected.isError, true);
    assert.match(rejected.content[0].text, /withheld/);
    assert.doesNotMatch(JSON.stringify(rejected), /unchecked fixture result/);
    assert.deepEqual(await call("read"), result());
  } finally {
    dispose();
    callback.dispose();
  }
}

for (const on_error of ["report", "withhold_result"]) {
  const config = {
    executable, binding, replacement_step: "mask", ready_path: "unused", ready_token: "fixture",
    // The read still opens the ordered callback chain through its observer.
    hooks: [{
      event: "tool.after", step: "observe", on_error: "report", budget_ms: 1000,
      replace_result: false, event_tools: ["*"], step_tools: ["read"],
    }, {
      event: "tool.after", step: "mask", on_error, budget_ms: 1000,
      replace_result: true, event_tools: ["*"], step_tools: ["bash"],
    }],
  };
  await pi(config);
  await deepseek(config);
}
