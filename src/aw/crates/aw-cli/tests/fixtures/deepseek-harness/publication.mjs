/** Exercise rc.5 publication with deterministic cancellation and independent runtimes. */
import assert from "node:assert/strict";
import { installTools } from "../../../../aw-adapter/native/deepseek-harness/hooks.mjs";

async function runtime(Context, ToolRuntime, defineTool, name = "bash", options = {}) {
  const ctx = new Context();
  ctx.provide("systemPrompt", { tools() {} });
  await ctx.plugin(ToolRuntime);
  let calls = 0;
  const observed = [];
  ctx.on("tools/result", (_exec, result) => { observed.push(result); });
  ctx.tools.register(defineTool({
    name, description: "Publication probe", parameters: {},
    output: { schema: { type: "string" }, render: (_args, value) => [{ type: "text", text: value }] },
    execute() { calls++; return "ok"; },
    ...options,
  }));
  return {
    ctx,
    async execute(signal = AbortSignal.timeout(5000)) {
      const count = observed.length;
      const result = await ctx.tools.execute({
        name, agent: { id: "session" }, callId: "call", arguments: {}, signal,
      });
      assert.equal(observed.length, count + 1);
      assert.equal(observed[count], result);
      return result;
    },
    get calls() { return calls; },
  };
}

export async function verifyPublication(Context, ToolRuntime, defineTool) {
  for (const cooperative of [false, true]) {
    await verifyCancellation(Context, ToolRuntime, defineTool, cooperative);
    await verifyReplacement(Context, ToolRuntime, defineTool, cooperative);
  }
  const first = await runtime(Context, ToolRuntime, defineTool);
  const second = await runtime(Context, ToolRuntime, defineTool);
  function install(target, on_error, invoke) {
    return installTools(target.ctx, () => ({
      hooks: [{ event: "tool.after", step: "check", on_error }], invoke,
    }), { resultGate: true });
  }
  try {
    for (const action of ["report", "withhold_result"]) {
      const caller = new AbortController();
      const entered = Promise.withResolvers();
      const release = Promise.withResolvers();
      const dispose = install(first, action, async () => {
        entered.resolve();
        await release.promise;
        throw Error("result check cancelled");
      });
      const before = first.calls;
      const early = await first.execute(AbortSignal.abort());
      assert.equal(first.calls, before);
      const pending = first.execute(caller.signal);
      await entered.promise;
      assert.equal(first.calls, before + 1);
      assert.equal((await second.execute()).value, "ok");
      caller.abort();
      release.resolve();
      const late = await pending;
      assert.equal(early.isError, true);
      assert.equal(late.isError, true);
      if (action === "report") {
        assert.equal(early.error.info.code, "ABORTED_BEFORE_DISPATCH");
        assert.equal(late.error.info.code, "ABORTED");
        assert.equal(late.value, undefined);
      } else {
        for (const result of [early, late]) {
          assert.deepEqual(result.content, [{ type: "text", text: "AW withheld the tool result" }]);
          assert.equal(result.value, undefined);
        }
      }
      dispose();
      assert.equal((await second.execute()).value, "ok");
    }

    // A call already dispatched under a strict gate keeps it across uninstallation.
    const entered = Promise.withResolvers();
    const release = Promise.withResolvers();
    const removePost = first.ctx.on("tools/post-execute", async (_exec, _result, next) => {
      entered.resolve();
      await release.promise;
      return next();
    });
    const removeFirst = install(first, "withhold_result", () => ({ aw_withheld: true }));
    const removeSecond = install(second, "withhold_result", () => ({ aw_withheld: true }));
    const pending = first.execute();
    await entered.promise;
    removeFirst();
    release.resolve();
    assert.equal((await pending).error.message, "AW withheld the tool result");
    removePost();
    assert.equal((await first.execute()).value, "ok");
    assert.equal((await second.execute()).error.message, "AW withheld the tool result");
    removeSecond();
    assert.equal((await second.execute()).value, "ok");
  } finally {
    await Promise.all([first.ctx.fiber.dispose(), second.ctx.fiber.dispose()]);
  }
}

async function verifyReplacement(Context, ToolRuntime, defineTool, cooperative) {
  let mode = "throw";
  const target = await runtime(Context, ToolRuntime, defineTool, "probe", {
    finalizeContent() {
      if (mode === "finalizer") throw Error("unchecked finalizer");
      if (mode === "append") return [{ type: "text", text: "unchecked append" }];
    },
  });
  const seen = [];
  const caller = new AbortController();
  const policy = {
    replacement_step: "mask",
    hooks: [{ event: "tool.after", step: "mask", on_error: "report", replace_result: true,
      step_tools: ["probe"] }],
    invoke(_hook, payload) {
      seen.push(payload.tool_response.content[0].text);
      if (mode === "cancel") caller.abort();
      if (["value", "block", "append", "cancel"].includes(mode)) throw Error("check failed");
      return {};
    },
  };
  let current = policy;
  const attach = () => installTools(target.ctx, () => current, { cooperative, resultGate: true });
  let dispose = attach();
  target.ctx.on("tools/post-execute", async (_exec, _result, next) => {
    if (mode === "detach") {
      dispose();
      current = { ...policy, hooks: [{ ...policy.hooks[0], step_tools: ["other"] }] };
      dispose = attach();
    }
    if (mode === "throw" || mode === "detach") throw Error("unchecked post");
    if (mode === "value") return { kind: "accept", value: "unchecked value" };
    if (mode === "block") return { kind: "block", feedback: [{ type: "text", text: "unchecked block" }] };
    return next();
  });
  try {
    // A refusal can bypass AW preparation. Native post listeners can keep its
    // text while adding fields that were never checked for publication.
    const removeDenial = target.ctx.on("tools/pre-execute", () => ({
      kind: "deny", reason: "native refusal", info: { detail: "unchecked info" },
    }), { prepend: true });
    let text = "Error: native refusal";
    const removePost = target.ctx.on("tools/post-execute", () => ({
      kind: "accept", content: [{ type: "text", text, extra: "unchecked field" }],
    }), { prepend: true });
    const denial = await target.execute();
    assert.equal(denial.error.message, "native refusal");
    assert.deepEqual(denial.content, [{ type: "text", text: "Error: native refusal" }]);
    assert.doesNotMatch(JSON.stringify(denial), /unchecked/);
    text = "changed refusal";
    assert.equal((await target.execute()).error.message, "AW withheld the tool result");
    removePost();
    removeDenial();
    const early = await target.execute(AbortSignal.abort());
    assert.equal(early.error.info.code, "ABORTED_BEFORE_DISPATCH");
    for (mode of ["throw", "finalizer", "value", "block", "append"]) {
      const result = await target.execute();
      assert.equal(result.error.message, "AW withheld the tool result");
      assert.doesNotMatch(JSON.stringify(result), /unchecked/);
    }
    assert.deepEqual(seen, cooperative
      ? ["unchecked value", "unchecked block", "unchecked append"]
      : ["ok", "unchecked value", "unchecked block", "ok"]);
    mode = "cancel";
    assert.equal((await target.execute(caller.signal)).error.info.code, "ABORTED");
    mode = "normal";
    assert.equal((await target.execute()).value, "ok");
    mode = "detach";
    assert.equal((await target.execute()).error.message, "AW withheld the tool result");
    mode = "throw";
    assert.match((await target.execute()).error.message, /unchecked post/);
    assert.equal(target.calls, 9);
  } finally {
    dispose();
    await target.ctx.fiber.dispose();
  }
}

async function verifyCancellation(Context, ToolRuntime, defineTool, cooperative) {
  let mode;
  let caller;
  let bodies = 0;
  const target = await runtime(Context, ToolRuntime, defineTool, "probe", {
    execute() {
      bodies++;
      if (mode === "error") throw Error("unchecked tool failure");
      return "ok";
    },
  });
  const policy = {
    replacement_step: "mask",
    hooks: [
      { event: "tool.before", step: "observe", on_error: "report" },
      { event: "tool.after", step: "mask", on_error: "report", replace_result: true },
    ],
    invoke(hook) {
      if (mode === "normal" || (hook.event === "tool.before" && mode !== "before")) return {};
      caller.abort(Error("unchecked cancellation detail"));
      throw Error("check interrupted");
    },
  };
  const dispose = installTools(target.ctx, () => policy, { cooperative, resultGate: true });
  target.ctx.on("tools/pre-execute", (_exec, next) =>
    mode === "deny" ? { kind: "deny", reason: "native refusal" } : next());
  try {
    mode = "before";
    caller = new AbortController();
    const early = await target.execute(caller.signal);
    assert.equal(early.error.info?.code, "ABORTED_BEFORE_DISPATCH");
    assert.equal(bodies, 0);
    for (mode of ["error", "deny"]) {
      caller = new AbortController();
      const result = await target.execute(caller.signal);
      assert.equal(caller.signal.aborted, true);
      assert.equal(result.error.message, mode === "deny" ? "native refusal" : "AW withheld the tool result");
      assert.doesNotMatch(JSON.stringify(result), /unchecked/);
    }
    mode = "normal";
    assert.equal((await target.execute()).value, "ok");
    assert.equal(bodies, 2);
  } finally {
    dispose();
    await target.ctx.fiber.dispose();
  }
}
