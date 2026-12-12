import test from "node:test";
import assert from "node:assert/strict";
import { qoderCapabilities, qoderInstallRoutes, qoderOptions } from "../src/index.mjs";

const hook = {
  event: "tool.before",
  step: "policy",
  on_error: "block",
  budget_ms: 100,
};
const payload = {
  hook_event_name: "PreToolUse",
  session_id: "session",
  tool_use_id: "call",
  tool_name: "Bash",
  tool_input: { command: "true" },
};
const native = () => ({
  hooks: { PreToolUse: [{ matcher: "Bash", hooks: [async () => ({})] }] },
  model: "native-model",
});
const scope = (invoke) => ({
  fallback: false,
  routes: { hooks: [hook], events: {} },
  invoke,
  abortEvent: async () => {},
});
const callback = (attached) =>
  attached.options.hooks.PreToolUse.at(-1).hooks[0];

test("native hooks/options survive composition and AW denial remains explicit", async () => {
  const options = native();
  const attached = qoderOptions(
    scope(async () => ({ code: 2, stdout: Buffer.from('"denied"') })),
    options,
  );
  assert.equal(attached.options.model, options.model);
  assert.equal(options.hooks.PreToolUse.length, 1);
  assert.equal(attached.options.hooks.PreToolUse.length, 2);
  assert.deepEqual(await attached.options.hooks.PreToolUse[0].hooks[0](payload, "call"), {});
  const result = await callback(attached)(payload, "call");
  assert.equal(result.hookSpecificOutput.permissionDecision, "deny");
  assert.throws(
    () =>
      qoderOptions(
        scope(() => {}),
        attached.options,
      ),
    /already installed/,
  );
});

test("application Hook rewrites respect the admitted tool selectors", async () => {
  const task = scope(assert.fail);
  task.routes.hooks = [{ ...hook, step_tools: ["bash"] }];
  const response = { hookSpecificOutput: { updatedInput: { label: "new" } } };
  const options = { hooks: { PreToolUse: [{ hooks: [async () => response] }] } };
  const wrapped = qoderOptions(task, options).options.hooks.PreToolUse[0].hooks[0];
  assert.equal((await wrapped(payload)).hookSpecificOutput.permissionDecision, "deny");
  assert.equal(await wrapped({ ...payload, tool_name: "Read" }), response);
  task.prepareAttached = async () => undefined;
  assert.equal((await wrapped(payload)).hookSpecificOutput.permissionDecision, "deny");
});

test("Provider and native identity failures deny, including lost transport", async () => {
  const task = scope(async () => {
    throw Error("sdk_step_failed");
  });
  const attached = qoderOptions(task, native());
  assert.equal(
    (await callback(attached)(payload, "call")).hookSpecificOutput
      .permissionDecision,
    "deny",
  );
  assert.equal(attached.failure.message, "AW callback unavailable");
  const mismatch = qoderOptions(
    scope(() => {
      throw Error("must not call");
    }),
    native(),
  );
  assert.equal(
    (await callback(mismatch)(payload, "other")).hookSpecificOutput
      .permissionDecision,
    "deny",
  );
  assert.equal(mismatch.failure.message, "AW callback unavailable");
  task.fallback = true;
  assert.equal((await callback(attached)(payload, "call")).hookSpecificOutput.permissionDecision, "deny");
  const abort = new AbortController();
  abort.abort();
  await assert.rejects(
    callback(attached)(payload, "call", { signal: abort.signal }),
  );
});

test("post-tool callback errors replace the result without interrupting the Query", async () => {
  const task = scope(async () => {
    throw Error("sdk_step_failed");
  });
  task.routes = postRoutes();
  let interrupts = 0;
  const attached = qoderOptions(task);
  attached.bind({
    interrupt: async () => {
      interrupts++;
    },
  });
  const run = attached.options.hooks.PostToolUse[0].hooks[0];
  const result = await run(
    { ...payload, hook_event_name: "PostToolUse", tool_response: "ok" },
    "call",
  );
  assert.match(result.hookSpecificOutput.updatedToolOutput, /withheld/);
  assert.equal(interrupts, 0);
  assert.equal(task.fallback, false);
});

test("native response errors drain the partial event before reporting denial", async () => {
  const order = [];
  const task = scope(async () => {
    order.push("invoke");
    return { code: 0, stdout: Buffer.from('{"unsupported":true}') };
  });
  task.routes.hooks.push({ ...hook, step: "later" });
  task.abortEvent = async (route, native) => {
    assert.equal(route.event, "tool.before");
    assert.equal(native.tool_use_id, "call");
    order.push("drained");
  };
  const attached = qoderOptions(task);
  const result = await callback(attached)(payload, "call");
  assert.equal(result.hookSpecificOutput.permissionDecision, "deny");
  assert.equal(attached.failure.message, "AW callback unavailable");
  assert.deepEqual(order, ["invoke", "drained"]);
});


test("native Qoder session starts are observed without changing native Hooks", async () => {
  assert.equal(qoderCapabilities(false).events["session.start"], undefined);
  assert.deepEqual(qoderCapabilities(false, true).events["session.start"], ["observe"]);
  const calls = [];
  const task = scope(async (selected, event) => {
    calls.push([selected.event, event.session_id]);
    return { code: 0, stdout: Buffer.alloc(0) };
  });
  task.routes.hooks = [{ ...hook, event: "session.start", on_error: "report" }];
  let preparations = 0;
  task.prepare = () => { preparations++; };
  const attached = qoderOptions(task);
  const run = attached.options.hooks.SessionStart[0].hooks[0];
  await run({ hook_event_name: "SessionStart", session_id: "session", source: "compact" });
  assert.deepEqual(calls, []);
  assert.equal(preparations, 0);
  assert.deepEqual(await run({ hook_event_name: "SessionStart", session_id: "session", source: "startup" }), {});
  assert.deepEqual(calls, [["session.start", "session"]]);
  assert.equal(preparations, 1);
});

const post = {
  ...payload,
  hook_event_name: "PostToolUse",
  tool_response: "SYNTHETIC_RAW_SECRET",
};
const failedPost = {
  ...payload,
  hook_event_name: "PostToolUseFailure",
  error: "synthetic failure",
};
const replacement = {
  hookSpecificOutput: {
    hookEventName: "PostToolUse",
    updatedToolOutput: "REVIEWED_SAFE_BODY",
  },
};
function postRoutes() {
  const observe = { ...hook, event: "tool.after", step: "observe", on_error: "report" };
  return {
    hooks: [observe, { ...observe, step: "replace", replace_result: true }],
    events: {
      "tool.after": {
        steps: { observe: "report", replace: "report" },
        replacement_step: "replace",
      },
    },
  };
}

test("public Qoder install only confirms the declared final Post replacement", () => {
  assert.deepEqual(qoderCapabilities(false).events["tool.after"], ["observe", "replace_result"]);
  assert.equal(qoderInstallRoutes(postRoutes(), false), true);
  for (const mutate of [
    ({ hooks }) => hooks.reverse(),
    ({ hooks }) => { hooks[0].replace_result = true; },
    ({ hooks }) => { hooks[1].replace_result = "true"; },
    ({ hooks }) => { hooks[1].replace_result = false; },
    ({ hooks }) => { hooks[1].step = "observe"; },
    ({ hooks }) => { hooks[1].on_error = "withhold_result"; },
    ({ hooks }) => hooks.push({ ...hook, replace_result: true }),
    ({ hooks }) => hooks.push({ ...hook, replace_input: true }),
    ({ events }) => { events["tool.after"].replacement_step = "observe"; },
    ({ events }) => { delete events["tool.after"]; },
    ({ events }) => { events["tool.before"] = { replacement_step: "forged" }; },
  ]) {
    const routes = postRoutes();
    mutate(routes);
    assert.equal(qoderInstallRoutes(routes, false), false);
    assert.throws(() => qoderOptions({ routes }), /invalid_qoder_sdk_routes/);
  }
});

test("unexpected Post directives are refused outside their event, tool and step", async () => {
  const block = { decision: "block", reason: "Exit code 7\nsafe" };
  for (const [name, input, forgedAt, forged] of [
    ["PostToolUse", post, "observe", replacement],
    ["PostToolUse", post, "replace", block],
    ["PostToolUseFailure", failedPost, "replace", replacement],
    ["PostToolUseFailure", failedPost, "observe", block],
    ["PostToolUseFailure", { ...failedPost, tool_name: "Read" }, "replace", block],
    ["PostToolUseFailure", failedPost, "replace", { ...block, reason: "" }],
    ["PostToolUseFailure", failedPost, "replace", { ...block, extra: true }],
  ]) {
    const task = scope(async (selected) => ({
      code: 0,
      stdout: Buffer.from(JSON.stringify(selected.step === forgedAt ? forged : {})),
    }));
    task.routes = postRoutes();
    const attached = qoderOptions(task);
    const result = await attached.options.hooks[name][0].hooks[0](input, "call");
    if (name === "PostToolUse")
      assert.match(result.hookSpecificOutput.updatedToolOutput, /withheld/);
    else
      assert.deepEqual(result, { decision: "block", reason: "AW result check failed" });
    assert.equal(attached.failure.message, "AW callback unavailable");
  }
});

test("a mid-callback disconnect never adopts a neutral reply for a protected result", async () => {
  const task = scope(async () => {
    task.fallback = true;
    return { code: 0, stdout: Buffer.alloc(0) };
  });
  task.routes = postRoutes();
  const attached = qoderOptions(task);
  const result = await attached.options.hooks.PostToolUse[0].hooks[0](post, "call");
  assert.match(result.hookSpecificOutput.updatedToolOutput, /withheld/);
  assert(!JSON.stringify(result).includes(post.tool_response));
  assert.equal((await callback(attached)(payload, "call")).hookSpecificOutput.permissionDecision, "deny");
});

test("cleanup faults preserve cancellation and never expose callback diagnostics", async () => {
  const abort = new AbortController();
  const cancelled = new Error("native cancellation");
  const task = scope(async () => { throw new Error(post.tool_response); });
  task.abortEvent = async () => { throw new Error(post.tool_response); };
  const attached = qoderOptions(task);
  assert.equal((await callback(attached)(payload, "call")).hookSpecificOutput.permissionDecision, "deny");
  assert(!attached.failure.message.includes(post.tool_response));
  task.abortEvent = async () => {
    abort.abort(cancelled);
    throw new Error(post.tool_response);
  };
  await assert.rejects(callback(attached)(payload, "call", { signal: abort.signal }), (e) => e === cancelled);
});

test("unmatched tools bypass payload copying while a shadow opens the full ordered event", async () => {
  const seen = [];
  const task = scope(async route => {
    seen.push(route.step);
    // Even a malformed enforcement decision from an observation must stay local.
    return { code: 2, stdout: Buffer.from('"unexpected denial"') };
  });
  task.routes.hooks = [
    { ...hook, step_tools: ["bash"], shadow: { step_tools: ["native:qoder-sdk:Read"], only: false } },
    { ...hook, step: "second", step_tools: ["bash"] },
  ];
  const attached = qoderOptions(task);
  const pre = callback(attached);
  const unrelated = { ...payload, tool_name: "Write", get tool_input() { throw Error("unexpected copy"); } };
  assert.deepEqual(await pre(unrelated, "call"), {});
  assert.deepEqual(seen, []);
  assert.equal(attached.failure, undefined);
  assert.deepEqual(await pre({ ...payload, tool_name: "Read" }, "call"), {});
  assert.deepEqual(seen, ["policy", "second"]);
  task.fallback = true;
  assert.deepEqual(await pre({ ...payload, tool_name: "Read" }, "call"), {});
  assert.equal((await pre(payload, "call")).hookSpecificOutput.permissionDecision, "deny");
});

test("a changed identity in the execution copy refuses only that call", async () => {
  let calls = 0;
  const pre = callback(qoderOptions(scope(async () => {
    calls++;
    return { code: 0, stdout: Buffer.from("{}") };
  })));
  let reads = 0;
  const changed = { ...payload, get tool_use_id() { return reads++ ? "changed" : "call"; } };
  assert.equal((await pre(changed, "call")).hookSpecificOutput.permissionDecision, "deny");
  assert.equal(calls, 0);
  assert.deepEqual(await pre(payload, "call"), {});
  assert.equal(calls, 1);
});

test("preinstalled callbacks stay neutral outside the admitted after policy during loss", async () => {
  const routes = postRoutes();
  for (const route of routes.hooks) route.event_tools = ["bash"];
  const task = {
    routes: { hooks: ["input.submit", "tool.before", "tool.after"].map(event => ({ event, budget_ms: 100 })) },
    prepare: async () => {},
    prepareAttached: async () => routes,
    attached: false,
  };
  const integration = qoderOptions(task);
  const { hooks } = integration.options;
  const prompt = hooks.UserPromptSubmit[0].hooks[0];
  assert.deepEqual(await prompt({ hook_event_name: "UserPromptSubmit" }), {});
  assert.deepEqual(await callback(integration)({ ...payload, tool_name: "Read" }, "call"), {});
  assert.deepEqual(await hooks.PostToolUse[0].hooks[0]({ ...post, tool_name: "Read" }, "call"), {});
  assert.equal(integration.failure, undefined);
  assert.equal((await callback(integration)(payload, "call")).hookSpecificOutput.permissionDecision, "deny");
  const reply = await hooks.PostToolUse[0].hooks[0](post, "call");
  assert.match(reply.hookSpecificOutput.updatedToolOutput, /withheld/);
  assert.deepEqual(await prompt({ hook_event_name: "UserPromptSubmit" }), {});
});

test("Qoder exposes admission errors to the installer and refuses only the unchecked call", async () => {
  const failure = Error("private deployment detail");
  const task = scope(assert.fail);
  task.prepareAttached = async () => { throw failure; };
  const attached = qoderOptions(task);
  const decision = await callback(attached)(payload, "call");
  assert.equal(decision.hookSpecificOutput.permissionDecision, "deny");
  assert(!JSON.stringify(decision).includes(failure.message));
  assert.equal(attached.failure, failure);
});

test("post-only assurance preserves native pre-hooks across large and repeated calls", async () => {
  for (const assurance of ["enforce", "best_effort"]) {
    const task = scope(assert.fail);
    task.connectionError = true;
    task.routes = {
      hooks: [{ ...hook, event: "tool.after", assurance, replace_result: true, on_error: "report" }],
      events: { "tool.after": { replacement_step: "policy", steps: { policy: "report" } } },
    };
    const rewrite = input => ({ hookSpecificOutput: { updatedInput: input.tool_input } });
    const options = { hooks: { PreToolUse: [{ hooks: [rewrite] }] } };
    const installed = qoderOptions(task, options).options.hooks;
    assert.equal(installed.PreToolUse.length, 1);
    assert.equal(installed.PreToolUse[0].hooks[0], rewrite);
    const input = { ...payload, tool_input: { text: "x".repeat(1024 * 1024) } };
    for (let i = 0; i < 257; i++) {
      const result = await installed.PreToolUse[0].hooks[0](input);
      assert.equal(result.hookSpecificOutput.updatedInput, input.tool_input);
    }
    const result = await installed.PostToolUse[0].hooks[0]({
      ...payload, hook_event_name: "PostToolUse", tool_response: "original",
    }, "call");
    if (assurance === "best_effort") assert.deepEqual(result, {});
    else assert.match(result.hookSpecificOutput.updatedToolOutput, /withheld/);
  }
});

test("optional post input is projected on the AW copy and report failures leave the Query usable", async (t) => {
  const input = { ...post, tool_name: "Write", tool_input: { content: "字".repeat(100000) } };
  const task = scope(assert.fail);
  task.routes = postRoutes();
  for (const route of task.routes.hooks) {
    route.assurance = "best_effort";
    route.optional_tool_input = true;
    route.step_tools = ["file_write"];
  }
  const integration = qoderOptions(task);
  const run = integration.options.hooks.PostToolUse[0].hooks[0];
  const diagnostic = t.mock.method(process.stderr, "write", () => true);
  assert.deepEqual(await run({ ...input, tool_name: "Read" }, "call"), {});
  assert.equal(diagnostic.mock.callCount(), 0);
  let received;
  task.invoke = async (_hook, frame) => {
    received = frame.tool_input;
    return { code: 0, stdout: Buffer.from("invalid response") };
  };
  assert.deepEqual(await run(input, "call"), {});
  assert.deepEqual(diagnostic.mock.calls.map(call => call.arguments), [["AW callback failed at PostToolUse: invalid_json\n"]]);
  assert.deepEqual(received, { aw_input_omitted: true });
  assert.equal(input.tool_input.content.length, 100000);
  assert.equal(integration.failure, undefined);
  task.routes.hooks[0].optional_tool_input = false;
  assert.deepEqual(await run(input, "call"), {});
  assert.deepEqual(received, input.tool_input);
  task.invoke = async () => { throw Error("event_size_limit"); };
  assert.deepEqual(await run(input, "call"), {});
  assert.deepEqual(diagnostic.mock.calls.at(-1).arguments, ["AW callback failed at PostToolUse: input_limit\n"]);
  assert.equal(integration.failure, undefined);
  task.prepareAttached = async () => { throw Error("offline"); };
  task.startupRoutes = task.routes;
  assert.deepEqual(await run(input, "call"), {});
  assert.equal(integration.failure, undefined);
});
