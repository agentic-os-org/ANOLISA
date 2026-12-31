import test from "node:test";
import assert from "node:assert/strict";
import { readFile, unlink, writeFile } from "node:fs/promises";
import { Admission, Instance } from "../../../typescript/src/client.mjs";
import { qoderCapabilities, qoderInstallRoutes, qoderOptions } from "../src/index.mjs";
import { before, fixture, rawResult, replacementOutput, reviewedResult } from "./qoder-bridge-fixture.mjs";

const observeResults = async (root) =>
  (await readFile(root + "/post.log", "utf8")).trim().split("\n").map(JSON.parse);

const consume = async (query) => {
  const types = [];
  for await (const message of query) types.push(message.type);
  return types;
};

test("bridge returns the final replacement and preserves the native Post group", async (t) => {
  const f = await fixture();
  t.after(() => f.close());
  await f.configureReplacement();
  const bridge = await f.bridge();
  await f.attach();
  const seen = [];
  const group = {
    matcher: "Bash",
    timeout: 4,
    hooks: [async (input) => { seen.push(input.tool_response); return {}; }],
  };
  const options = { hooks: { PostToolUse: [group] }, model: "existing-model" };
  assert.deepEqual(await consume(bridge.query({ prompt: "sensitive", options })), ["model", "result"]);
  assert.deepEqual(f.postOutputs, [{}, replacementOutput]);
  assert.deepEqual(seen, [rawResult]);
  assert.equal(options.hooks.PostToolUse.length, 1);
  assert.deepEqual(f.options[0].hooks.PostToolUse[0], group);
  assert.equal(f.options[0].model, options.model);
  const records = await observeResults(f.root);
  assert.deepEqual(records.map(({ operation }) => operation), ["record", "scan"]);
  const { result_projection, ...replacementTool } = records[1].tool;
  assert.deepEqual(records[0].tool, replacementTool);
  assert.equal(result_projection.text, rawResult);
});

test("an explicit before-only bridge requires reinstallation before admitting a new Post hook", async (t) => {
  const f = await fixture();
  t.after(() => f.close());
  const { spec } = f.configuration;
  spec.execution.explicit_hooks = true;
  spec.events["tool.before"].steps[0].assurance = "enforce";
  await writeFile(f.configFile, JSON.stringify(f.configuration));
  const bridge = await f.bridge();

  await f.configureReplacement();
  spec.events["tool.after"].required = false;
  for (const step of spec.events["tool.after"].steps) step.assurance = "best_effort";
  await writeFile(f.configFile, JSON.stringify(f.configuration));
  await assert.rejects(f.attach(), error => error.stdout.includes("qoder_bridge_reinstall_required"));
  assert.equal(bridge.lastError?.code, "qoder_bridge_reinstall_required");
});

test("replacement policy admits input and stops a denied tool before Post", async (t) => {
  const f = await fixture(true, true);
  t.after(() => f.close());
  await f.configureReplacement();
  const bridge = await f.bridge();
  await f.attach();

  const iterator = bridge.query({ prompt: "sensitive" })[Symbol.asyncIterator]();
  assert.equal((await iterator.next()).value.type, "model");
  await writeFile(f.root + "/deny", "");
  assert((await iterator.next()).done);
  assert.deepEqual(f.calls, ["input", "model", "denied"]);
  assert.deepEqual(f.postOutputs, []);
  await assert.rejects(observeResults(f.root), { code: "ENOENT" });
});

async function admittedPost(t) {
  const f = await fixture();
  await f.configureReplacement();
  const cwd = f.root + "/work";
  const instance = new Instance({
    endpoint: f.root + "/state/aw.sock",
    target: "app",
    availability: "required",
    cwd,
    capabilities: qoderCapabilities(false),
    install: (routes) => qoderInstallRoutes(routes, false),
  });
  const admission = new Admission(instance, { events: ["tool.after"], cwd });
  t.after(async () => {
    try {
      await admission.close();
    } finally {
      try {
        await instance.close();
      } finally {
        await f.close();
      }
    }
  });
  const integration = qoderOptions(admission);
  instance.listen();
  await f.attach();
  return { f, cwd, admission, integration };
}

test("a preinstalled native wrapper uses the acknowledged Admission replacement routes", async (t) => {
  const { f, cwd, admission, integration } = await admittedPost(t);
  const run = integration.options.hooks.PostToolUse[0].hooks[0];
  const payload = {
    ...before,
    hook_event_name: "PostToolUse",
    cwd,
    tool_response: { stdout: rawResult, metadata: "retained" },
  };
  assert.deepEqual(await run(payload, "call"), {
    hookSpecificOutput: {
      hookEventName: "PostToolUse",
      updatedToolOutput: JSON.stringify({ metadata: "retained", stdout: reviewedResult }),
    },
  });
  assert.equal(integration.failure, undefined);
  assert.equal(admission.routes.hooks.find((h) => h.step === "replace").replace_result, true);
  const records = await observeResults(f.root);
  assert.deepEqual(records.map(({ operation }) => operation), ["record", "scan"]);
});

test("a protected Bash exit with a failed check leaves the same Admission usable", async (t) => {
  const { f, cwd, integration } = await admittedPost(t);
  const { PostToolUseFailure, PostToolUse } = integration.options.hooks;
  const failed = PostToolUseFailure[0].hooks[0];
  const post = PostToolUse[0].hooks[0];
  const native = { ...before, cwd, hook_event_name: "PostToolUseFailure", is_interrupt: false };
  await writeFile(f.root + "/fail", "");
  const error = `Exit code 23\n${rawResult}`;
  const expected = {
    decision: "block",
    reason: "Exit code 23\nAW could not check the tool output. The tool already ran. Its result was withheld.",
  };
  assert.deepEqual(await failed({ ...native, error }, "call"), expected);
  assert.equal(integration.failure, undefined);
  await unlink(f.root + "/fail");
  const clipped = error.padEnd(10_000, "a") + "\n[truncated]";
  assert.deepEqual(await failed({ ...native, tool_use_id: "clip", error: clipped }, "clip"), expected);
  assert.equal(integration.failure, undefined);
  assert.deepEqual(await post({
    ...before, cwd, tool_use_id: "next", hook_event_name: "PostToolUse", tool_response: rawResult,
  }, "next"), replacementOutput);
  assert.equal(integration.failure, undefined);
  assert.deepEqual((await observeResults(f.root)).map(r => [r.operation, r.tool.call_id]), [
    ["record", "call"], ["scan", "call"], ["record", "clip"], ["record", "next"], ["scan", "next"],
  ]);
});

test("a returned Bash exit uses the reviewed reason and keeps application cleanup", async (t) => {
  const f = await fixture();
  t.after(() => f.close());
  await f.configureReplacement();
  const bridge = await f.bridge();
  await f.attach();
  const seen = [];
  const cleanup = async input => { seen.push(input.error); return {}; };
  const options = { hooks: { PostToolUseFailure: [{ matcher: "Bash", hooks: [cleanup] }] } };
  assert.deepEqual(await consume(bridge.query({ prompt: "bash-exit", options })), ["model", "result"]);
  assert.deepEqual(seen, [`Exit code 7\n${rawResult}`]);
  assert.deepEqual(f.postOutputs, [{}, { decision: "block", reason: `Exit code 7\n${reviewedResult}` }]);
  const records = await observeResults(f.root);
  assert.deepEqual(records.map(r => r.operation), ["record", "scan"]);
  assert.equal(records[1].tool.result.is_error, true);
  assert.equal(records[1].tool.result_projection.status, "error");
  assert.equal(records[1].tool.result_projection.text, seen[0]);
});

test("failures outside the Bash exit envelope have no replaceable slot", async (t) => {
  const f = await fixture();
  t.after(() => f.close());
  await f.configureReplacement();
  const bridge = await f.bridge();
  await f.attach();
  assert.deepEqual(await consume(bridge.query({ prompt: "failure" })), ["model", "result"]);
  assert.deepEqual(f.postOutputs, [{}]);
  assert.deepEqual(await consume(bridge.query({ prompt: "sensitive-failure" })), ["model", "result"]);
  assert.deepEqual(f.postOutputs, [{}, { decision: "block", reason: "AW result check failed" }]);
  const records = await observeResults(f.root);
  assert.deepEqual(records.map(({ operation }) => operation), ["record", "scan", "record", "scan"]);
  for (const { tool } of records) {
    assert.equal(tool.result.is_error, true);
    assert.equal(tool.result_projection, undefined);
  }
});

async function bestEffortPost(t, run) {
  const f = await fixture(false);
  t.after(() => f.close());
  await f.configureReplacement();
  const { spec } = f.configuration;
  spec.execution.explicit_hooks = true;
  delete spec.events["tool.before"];
  for (const step of spec.events["tool.after"].steps) {
    step.assurance = "best_effort";
    step.optional_tool_input = true;
  }
  await writeFile(f.configFile, JSON.stringify(f.configuration));
  const bridge = await f.bridge({
    query: ({ options: { hooks } }) => ({
      async close() {},
      async *[Symbol.asyncIterator]() {
        await run((id, fields) => {
          const name = fields.error ? "PostToolUseFailure" : "PostToolUse";
          return hooks[name].at(-1).hooks[0]({
            ...before, cwd: f.root + "/work", hook_event_name: name, tool_use_id: id, ...fields,
          }, id);
        }, f.root);
        yield { type: "result" };
      },
    }),
  });
  await f.attach();
  assert.deepEqual(await consume(bridge.query({ prompt: "tool" })), ["result"]);
  return observeResults(f.root);
}

test("best-effort failed Bash checks recover on the next tool in the same Query", async (t) => {
  const records = await bestEffortPost(t, async (post, root) => {
    await writeFile(root + "/fail", "");
    assert.deepEqual(await post("call", { error: `Exit code 7\n${rawResult}` }), {});
    await unlink(root + "/fail");
    assert.deepEqual(await post("next", { tool_response: rawResult }), replacementOutput);
  });
  assert.deepEqual(records.map(r => r.operation), ["record", "scan", "record", "scan"]);
});

test("clipped failures keep the original result without scanning a partial diagnostic", async (t) => {
  const full = `Exit code 7\n${rawResult}`.padEnd(10_000, "a");
  const clip = text => text.slice(0, 10_000) + "\n[truncated]";
  const records = await bestEffortPost(t, async post => {
    assert.deepEqual(await post("prefix", { error: clip(full + "safe-end") }), {});
    assert.deepEqual(await post("tail", { error: clip("Exit code 7\n".padEnd(10_000) + rawResult) }), {});
    assert.deepEqual(await post("split", { error: clip(full.slice(0, -1) + "🦀") }), {});
    assert.deepEqual(await post("complete", { error: full }),
      { decision: "block", reason: `Exit code 7\n${reviewedResult}` });
  });
  assert.deepEqual(records.map(r => [r.operation, r.tool.call_id]), [
    ["record", "prefix"], ["record", "tail"], ["record", "split"],
    ["record", "complete"], ["scan", "complete"],
  ]);
});

test("omitting large Bash inputs preserves the failure's execution mode", async (t) => {
  const modes = [{ pty: true }, { run_in_background: true }, { pty: false, run_in_background: false }];
  const records = await bestEffortPost(t, async post => {
    for (const [i, mode] of modes.entries()) {
      const tool_input = { command: "run", description: "x".repeat(270_000), ...mode };
      const reply = await post(String(i), { tool_input, error: `Exit code 7\n${rawResult}` });
      if (mode.pty || mode.run_in_background) assert.deepEqual(reply, {});
      else assert.deepEqual(reply, { decision: "block", reason: `Exit code 7\n${reviewedResult}` });
    }
  });
  const scans = records.filter(r => r.operation === "scan");
  assert.deepEqual(scans.map(r => r.tool.input), modes.map(mode => ({ aw_input_omitted: true, ...mode })));
  assert.deepEqual(scans.map(r => !!r.tool.result_projection), [false, false, true]);
});

test("a failed result check replaces the whole output and allows the next tool in the same Query", async (t) => {
  const f = await fixture(false);
  t.after(() => f.close());
  await f.configureReplacement();
  const outputs = [];
  let interrupts = 0;
  const bridge = await f.bridge({
    query: ({ options }) => ({
      async close() {},
      async interrupt() { interrupts++; },
      async *[Symbol.asyncIterator]() {
        const post = options.hooks.PostToolUse.at(-1).hooks[0];
        for (const id of ["first", "second"]) {
          if (id === "first") await writeFile(f.root + "/fail", "");
          else await unlink(f.root + "/fail");
          const reply = await post({
            ...before, cwd: f.root + "/work", tool_use_id: id,
            hook_event_name: "PostToolUse",
            tool_response: id === "first"
              ? { stdout: rawResult, stderr: rawResult, metadata: rawResult }
              : rawResult,
          }, id);
          outputs.push(reply);
        }
        yield { type: "result" };
      },
    }),
  });
  await f.attach();
  assert.deepEqual(await consume(bridge.query({ prompt: "sensitive" })), ["result"]);
  assert.deepEqual(outputs, [{
    hookSpecificOutput: {
      hookEventName: "PostToolUse",
      updatedToolOutput: "AW could not check the tool output. The tool already ran. Its result was withheld.",
    },
  }, replacementOutput]);
  assert.equal(interrupts, 0);
  assert.deepEqual((await observeResults(f.root)).map(r => r.operation), ["record", "scan", "record", "scan"]);
  assert.equal(bridge.state, "ready");
});

test("after-only selection leaves oversized unrelated callbacks local and keeps matching checks", async (t) => {
  const f = await fixture(false);
  t.after(() => f.close());
  await f.configureReplacement();
  const spec = f.configuration.spec;
  delete spec.events["tool.before"];
  spec.events["tool.after"].match = { tools: ["native:qoder-sdk:Bash"] };
  await writeFile(f.configFile, JSON.stringify(f.configuration));
  const large = "x".repeat(600_000);
  const bridge = await f.bridge({
    query: ({ options }) => ({
      async close() {},
      async *[Symbol.asyncIterator]() {
        const pre = options.hooks.PreToolUse.at(-1).hooks[0];
        const post = options.hooks.PostToolUse.at(-1).hooks[0];
        const base = { ...before, cwd: f.root + "/work" };
        assert.deepEqual(await pre({
          ...base, tool_name: "Write", tool_input: { content: large }, tool_use_id: "write",
        }, "write"), {});
        const result = { ...base, hook_event_name: "PostToolUse", tool_response: large };
        assert.deepEqual(await post({ ...result, tool_name: "Read" }, "call"), {});
        assert.deepEqual(await post({
          ...result, tool_use_id: "next", tool_response: rawResult,
        }, "next"), replacementOutput);
        yield { type: "result" };
      },
    }),
  });
  await f.attach();
  assert.deepEqual(await consume(bridge.query({ prompt: "tool" })), ["result"]);
  assert.deepEqual((await observeResults(f.root)).map(r => r.operation), ["record", "scan"]);
});

test("loss at Post withholds the current output and denies new tools until admission recovers", async (t) => {
  const f = await fixture(false);
  t.after(() => f.close());
  await f.configureReplacement();
  const bridge = await f.bridge();
  await f.attach();
  const options = {
    hooks: { PostToolUse: [{ hooks: [async () => { await f.stopService(); return {}; }] }] },
  };
  assert.deepEqual(await consume(bridge.query({ prompt: "sensitive", options })), ["model", "result"]);
  assert.equal(f.postOutputs.length, 2);
  assert.match(f.postOutputs[1].hookSpecificOutput.updatedToolOutput, /withheld/);
  assert(!JSON.stringify(f.postOutputs).includes(rawResult));
  assert.deepEqual(await consume(bridge.query({ prompt: "sensitive" })), ["model"]);
  assert.deepEqual(f.calls, ["model", "tool", "model", "denied"]);
  await assert.rejects(observeResults(f.root), { code: "ENOENT" });
  assert.equal(bridge.state, "unavailable");
  await f.attach();
  assert.deepEqual(await consume(bridge.query({ prompt: "sensitive" })), ["model", "result"]);
  assert.deepEqual(f.postOutputs.at(-1), replacementOutput);
  assert.equal(f.calls.filter(call => call === "tool").length, 2);
});

test("an admitted Query keeps selector boundaries after loss without replaying work", async (t) => {
  const f = await fixture(false);
  t.after(() => f.close());
  await f.configureReplacement();
  const { events } = f.configuration.spec;
  delete events["tool.before"];
  events["tool.after"].match = { tools: ["bash", "file_read"] };
  events["tool.after"].steps[1].match = { tools: ["native:qoder-sdk:Bash"] };
  await writeFile(f.configFile, JSON.stringify(f.configuration));
  const bridge = await f.bridge({
    query: ({ options: { hooks } }) => ({
      async close() {},
      async *[Symbol.asyncIterator]() {
        const pre = hooks.PreToolUse.at(-1).hooks[0];
        const post = hooks.PostToolUse.at(-1).hooks[0];
        const bash = { ...before, cwd: f.root + "/work" };
        assert.deepEqual(await pre(bash, "call"), {});
        await f.stopService();
        const reply = await post({
          ...bash, hook_event_name: "PostToolUse", tool_response: rawResult,
        }, "call");
        assert.match(reply.hookSpecificOutput.updatedToolOutput, /withheld/);
        assert(!JSON.stringify(reply).includes(rawResult));
        assert.equal((await pre({ ...bash, tool_use_id: "blocked" }, "blocked"))
          .hookSpecificOutput.permissionDecision, "deny");
        for (const tool_name of ["Read", "Write"]) {
          const other = { ...bash, tool_name, tool_use_id: tool_name };
          assert.deepEqual(await pre(other, tool_name), {});
          assert.deepEqual(await post({
            ...other, hook_event_name: "PostToolUse", tool_response: "public",
          }, tool_name), {});
        }
        yield { type: "result" };
      },
    }),
  });
  await f.attach();
  assert.deepEqual(await consume(bridge.query({ prompt: "tool" })), ["result"]);
});

test("a detached low-level Task guards advertised boundaries without interrupting the host", async (t) => {
  const f = await fixture(false);
  t.after(() => f.close());
  const instance = new Instance({
    endpoint: f.root + "/state/aw.sock",
    target: "app",
    availability: "native_fallback",
    capabilities: qoderCapabilities(true),
    install: () => true,
  });
  t.after(() => instance.close());
  const task = await instance.task();
  const { hooks } = qoderOptions(task).options;
  const input = await hooks.UserPromptSubmit[0].hooks[0]({ hook_event_name: "UserPromptSubmit" });
  assert.equal(input.decision, "block");
  const pre = await hooks.PreToolUse[0].hooks[0](before, "call");
  assert.equal(pre.hookSpecificOutput.permissionDecision, "deny");
  const post = await hooks.PostToolUse[0].hooks[0]({
    ...before, hook_event_name: "PostToolUse", tool_response: rawResult,
  }, "call");
  assert.match(post.hookSpecificOutput.updatedToolOutput, /withheld/);
  await task.close();
});
