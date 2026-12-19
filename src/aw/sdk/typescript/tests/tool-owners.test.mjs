import assert from "node:assert/strict";
import test from "node:test";
import { confirmToolOwners, toolSources } from "../src/source-profile.mjs";
import { sourceCapabilities } from "../src/sources.mjs";
import { fakeSource } from "./source-fixture.mjs";

test("each selected phase requires exactly one declared owner", () => {
  const sources = toolSources(sourceCapabilities(), {
    "tool.before": { mode: "observe", effects: ["observe"], failure_actions: [] },
  });
  const hooks = [{ event: "tool.before" }, { event: "tool.after" }];
  const owners = { "tool.before": "native", "tool.after": "js" };
  for (const invalid of [
    null, [], { "tool.before": "js" }, { ...owners, "tool.after": "native" },
    { ...owners, "tool.after": "python" }, { ...owners, "input.submit": "js" },
  ]) {
    assert.throws(() => confirmToolOwners({ hooks, tool_owners: invalid }, sources),
      { code: "sdk_tool_source_incomplete" });
  }
  const confirmed = confirmToolOwners({ hooks, tool_owners: owners }, sources);
  owners["tool.after"] = "native";
  assert.equal(confirmed["tool.after"], "js");
  assert(Object.isFrozen(confirmed));
});

test("unselected tools preserve opaque arguments and skip buffering and callbacks", async () => {
  const { source, tasks } = fakeSource(async () => ({ decision: "continue" }));
  source.instance.options.capabilities.failure_actions = { "tool.after": ["withhold_result"] };
  await source.withSession({}, async session => {
    await session.prepare();
    const task = tasks[0];
    task.routes.hooks = [
      { event: "tool.before", event_tools: ["read", "write"], step_tools: ["native:sdk:read"] },
      { event: "tool.after", event_tools: ["native:sdk:*"], step_tools: ["write"],
        on_error: "withhold_result" },
    ];
    await session.prepare();
    const value = {};
    value.self = value;
    const { input, callId, decision } = await session.beforeTool("other", value);
    assert.equal(input, value);
    assert.equal(decision.coverage, "checked");
    assert.equal((await session.afterTool("other", value, value, { callId })).coverage, "checked");
    const options = { name: "other", extractInput: assert.fail, extractResult: assert.fail };
    const native = session.wrapTool(arg => arg, options);
    assert.equal(await native(value), value);
    const custom = session.wrapTool(arg => arg, { ...options, snapshotArg: arg => new Map(arg) });
    const request = new Map([["command", "first"]]);
    const pending = custom(request);
    request.set("command", "second");
    assert.equal((await pending).get("command"), "first");
    const failure = new Error("native failure");
    const fail = session.wrapTool(() => { throw failure; }, options);
    await assert.rejects(fail(value), error => error === failure);
    const stream = session.wrapToolStream(async function* (arg) { yield arg; }, options);
    const seen = [];
    for await (const item of stream(value)) seen.push(item);
    assert.equal(seen[0], value);
    assert.deepEqual(task.events, []);
    assert.equal(await session.wrapTool(() => value, { name: "read" })({}), value);
    const write = session.wrapTool(arg => {
      arg.key = "changed";
      return "done";
    }, { name: "write", extractInput: arg => arg });
    assert.equal(await write({ key: "original" }), "done");
    assert.deepEqual(task.events.at(-1)[1].input, { key: "original" });
    assert.deepEqual(task.events.map(([event, payload]) => [event, payload.name]), [
      ["tool.before", "read"], ["tool.after", "write"],
    ]);
  });
});

test("implicit observers and shadow selectors still open their phase", async () => {
  const { source, tasks } = fakeSource(async () => ({ decision: "continue" }));
  await source.withSession({}, async session => {
    await session.prepare();
    tasks[0].routes.hooks = [
      { event: "tool.before", shadow: { only: true, step_tools: ["run"] } },
      { event: "tool.after", step: "$aw.observe" },
    ];
    for (const name of ["other", "run"])
      await session.wrapTool(() => "done", { name })({});
    assert.deepEqual(tasks[0].events.map(([event]) => event), ["tool.after", "tool.before", "tool.after"]);
  });
});

test("coverage follows the admitted phase on each reload without dispatching misses", async () => {
  const { source, tasks } = fakeSource(assert.fail, { reloadable: true });
  const open = source.instance.task;
  for (const event of [undefined, "tool.before", "tool.after", undefined]) {
    source.instance.task = async () => {
      const task = await open();
      task.routes.hooks = event ? [{ event, event_tools: ["run"], step_tools: ["write"] }] : [];
      return task;
    };
    await source.withSession({}, async session => {
      const { callId, decision } = await session.beforeTool("read", {});
      const reply = await session.afterTool("read", {}, "ok", { callId });
      assert.equal(decision.coverage, event === "tool.before" ? "checked" : "not_configured");
      assert.equal(reply.coverage, event === "tool.after" ? "checked" : "not_configured");
      assert.equal(await session.wrapTool(() => "ok", { name: "read" })({}), "ok");
      assert.deepEqual(tasks.at(-1).events, []);
    });
  }
});
