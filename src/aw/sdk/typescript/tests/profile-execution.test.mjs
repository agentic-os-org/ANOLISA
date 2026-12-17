import assert from "node:assert/strict";
import { unlinkSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { Readable } from "node:stream";
import test from "node:test";

import { runToolExecution } from "../src/execution-context.mjs";
import { functionCodeSha256, ProfileSource } from "../src/profile-source.mjs";
import { currentExecutionContext, SourceDenied } from "../src/sources.mjs";
import {
  appFixture,
  field,
  hook,
  installProfile,
  policyFixture,
  profile,
  target,
  toolRoutes,
} from "./profile-fixture.mjs";

async function setup(t, code, shapes) {
  const { root, entry } = appFixture(t, { "main.cjs": code });
  const app = createRequire(entry)("profile-fixture");
  const service = await policyFixture(t, root, [toolRoutes[0]]);
  const targets = Object.entries(shapes).map(([name, call]) =>
    target(name, {
      call,
      code_sha256: functionCodeSha256(app[name]),
      hooks: { "tool.before": hook(["block", "replace_input"], ["block"]) },
      fields: {
        tool_name: { const: name },
        input: field("arg.0", "json"),
        session_id: field("arg.1.session"),
        call_id: field("arg.1.call"),
      },
    }),
  );
  const source = await installProfile(
    t,
    profile(targets, { origin: "custom" }),
    {
      resolveFrom: entry,
    },
  );
  await source.activate({ endpoint: service.endpoint, target: "fixture" });
  return { app, service, source };
}

const a = { session: "a", call: "one" };
const b = { session: "b", call: "two" };

test(
  "nested operations see only the admitted profile call",
  { timeout: 10000 },
  async (t) => {
    const { app, service, source } = await setup(
      t,
      `exports.run = async (input, host, operation, wait) => {
      await wait?.();
      return operation(input.command);
    };`,
      { run: "async" },
    );
    const entered = Promise.withResolvers();
    const resume = Promise.withResolvers();
    const late = Promise.withResolvers();
    const seen = [];
    const copies = [];
    function operation(command) {
      seen.push(currentExecutionContext());
      copies.push(late.promise.then(currentExecutionContext));
      return command;
    }
    const first = app.run({ command: "raw:first" }, a, operation, () => {
      entered.resolve();
      return resume.promise;
    });
    await entered.promise;
    assert.equal(currentExecutionContext(), undefined);
    assert.equal(await app.run({ command: "second" }, b, operation), "second");
    resume.resolve();
    assert.equal(await first, "safe:first");
    assert.deepEqual(seen, [
      { taskId: "task", sessionId: "b", callId: "two", toolName: "run" },
      { taskId: "task", sessionId: "a", callId: "one", toolName: "run" },
    ]);
    await assert.rejects(
      app.run({ command: "blocked" }, a, operation),
      SourceDenied,
    );
    for (const key of ["session", "call"]) {
      const host = { ...a };
      const pending = app.run({}, host, operation);
      host[key] = "changed";
      await assert.rejects(pending, { code: "source_input_mutated" });
    }
    assert.equal(seen.length, 2);
    const failure = new Error("native failure");
    await assert.rejects(
      app.run({}, b, () => {
        operation();
        throw failure;
      }),
      (e) => e === failure,
    );
    assert.equal(currentExecutionContext(), undefined);
    late.resolve();
    assert.deepEqual(await Promise.all(copies), [
      undefined,
      undefined,
      undefined,
    ]);
    assert.equal(service.events().length, 6);
    await source.teardown();
  },
);

test("worker admission scopes native calls, iterator reads and cleanup", async (t) => {
  const { app, source } = await setup(
    t,
    `exports.run = (input, host, operation) => operation();
    exports.deferred = (input, host, operation) => ({ then(resolve) { resolve(operation()); } });
    exports.sync = function* (input, host, operation) {
      try { yield operation(); } finally { operation(); }
    };
    exports.stream = async function* (input, host, operation) {
      try { await Promise.resolve(); yield operation(); } finally { operation(); }
    };`,
    { run: "sync", deferred: "async", sync: "sync_iter", stream: "async_iter" },
  );
  const seen = [];
  function operation() {
    const current = currentExecutionContext();
    seen.push(current.toolName);
    assert.equal(current.taskId, "task");
    assert.equal(current.sessionId, "a");
    assert.equal(current.callId, "one");
    return current.callId;
  }
  const opaque = Promise.resolve("opaque");
  assert.equal(
    app.run({}, a, () => opaque),
    opaque,
  );
  assert.equal(await app.deferred({}, a, operation), "one");
  assert.equal(
    app.run({}, a, () => {
      const parent = currentExecutionContext();
      app.run({}, b, () =>
        assert.equal(currentExecutionContext().callId, "two"),
      );
      assert.equal(currentExecutionContext(), parent);
      return operation();
    }),
    "one",
  );
  for (const name of ["sync", "stream"]) {
    const items = app[name]({}, a, operation);
    assert.deepEqual(await items.next(), { done: false, value: "one" });
    assert.equal(currentExecutionContext(), undefined);
    await items.return();
    assert.equal(currentExecutionContext(), undefined);
  }
  assert.deepEqual(seen, [
    "deferred",
    "run",
    "sync",
    "sync",
    "stream",
    "stream",
  ]);
  await source.teardown();
});

test("fallback masks an outer tool only during native steps", async (t) => {
  const { root, entry } = appFixture(t, {
    "main.cjs": `exports.sync = op => op();
      exports.async = async op => { await Promise.resolve(); return op(); };
      exports.items = function* (op) { try { yield op(); } finally { op(); } };
      exports.stream = async function* (op) { try { yield op(); } finally { op(); } };
      exports.read = value => value;`,
  });
  const targets = Object.entries({
    sync: "sync",
    async: "async",
    items: "sync_iter",
    stream: "async_iter",
    read: "async_iter",
  }).map(([name, call]) =>
    target(name, {
      call,
      hooks: { "tool.before": hook() },
      fields: { tool_name: { const: name }, input: field("arg.0", "json") },
    }),
  );
  const source = await installProfile(t, profile(targets), {
    resolveFrom: entry,
    availability: "native_fallback",
  });
  const app = createRequire(entry)("profile-fixture");
  await source.activate({
    endpoint: join(root, "missing.sock"),
    target: "fixture",
  });
  let calls = 0;
  function operation() {
    calls++;
    assert.equal(currentExecutionContext(), undefined);
    return "ok";
  }
  const cached = { ...app };
  const readable = Readable.from(["ok"]);
  assert.equal(cached.read(readable), readable);
  readable.destroy();
  async function checkCached() {
    const parent = currentExecutionContext();
    assert.equal(cached.sync(operation), "ok");
    assert.equal(await cached.async(operation), "ok");
    for (const name of ["items", "stream"]) {
      const items = cached[name](operation);
      assert.deepEqual(await items.next(), { value: "ok", done: false });
      assert.equal(currentExecutionContext(), parent);
      await items.return();
      assert.equal(currentExecutionContext(), parent);
    }
  }
  await runToolExecution({ taskId: "outer" }, async () => {
    await checkCached();
    const closing = source.teardown();
    await checkCached();
    await closing;
    await checkCached();
  });
  assert.equal(calls, 18);
});

for (const call of ["sync", "async"])
  test(`a lost after-only ${call} binding stops publishing its task ID`, async (t) => {
    const { root, entry } = appFixture(t, {
      "main.cjs": `exports.read = ${call === "async" ? "async" : ""} op => op();`,
    });
    const service = await policyFixture(t, root, [
      {
        event: "tool.after",
        step: "record",
        on_error: "report",
        budget_ms: 1000,
      },
    ]);
    const doc = profile([
      target("read", {
        call,
        hooks: { "tool.after": hook([], ["report"]) },
        fields: { tool_name: { const: "read" }, result: field("result") },
      }),
    ]);
    const source = await ProfileSource.probe(doc, {
      resolveFrom: entry,
      availability: "native_fallback",
    });
    source.install();
    await source.verify();
    const { read } = createRequire(entry)("profile-fixture");
    await source.activate({ endpoint: service.endpoint, target: "fixture" });
    try {
      const operation = () => currentExecutionContext()?.taskId ?? "offline";
      assert.equal(await read(operation), "task");
      unlinkSync(service.endpoint);
      assert.equal(await read(operation), "task");
      assert.equal(await read(operation), "offline");
    } finally {
      await assert.rejects(source.teardown(), {
        code: "source_cleanup_unconfirmed",
      });
    }
  });

test("a change to call_id during session.start prevents tool.before", async (t) => {
  const { root, entry } = appFixture(t, {
    "main.cjs": "exports.run = async () => 1;",
  });
  const service = await policyFixture(t, root, [
    {
      event: "session.start",
      step: "record",
      on_error: "report",
      budget_ms: 1000,
    },
    toolRoutes[0],
  ]);
  const source = await installProfile(
    t,
    profile([
      target("run", {
        call: "async",
        hooks: {
          "session.start": hook([], ["report"]),
          "tool.before": hook(["block", "replace_input"], ["block"]),
        },
        fields: {
          tool_name: { const: "run" },
          call_id: field("arg.1.call"),
          input: field("arg.0", "json"),
        },
      }),
    ]),
    { resolveFrom: entry },
  );
  await source.activate({ endpoint: service.endpoint, target: "fixture" });
  const host = { call: "one" };
  const pending = createRequire(entry)("profile-fixture").run({}, host);
  host.call = "two";
  await assert.rejects(pending, { code: "source_input_mutated" });
  assert.deepEqual(
    service.events().map(({ event }) => event),
    ["session.start"],
  );
  await source.teardown();
});
