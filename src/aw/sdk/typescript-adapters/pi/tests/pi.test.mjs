import test from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, writeFile, rm } from "node:fs/promises";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { AwError, Instance } from "../../../typescript/src/client.mjs";
import { installSessionBridge } from "../../../../crates/aw-adapter/native/pi/bridge.mjs";
import { runPiWorker } from "../src/index.mjs";
import {
  approvalRelease,
  piProfile,
  strictOutputRelease,
  workerBinding,
} from "../../../../crates/aw-adapter/native/pi/sdk.mjs";

const execute = promisify(execFile);
const binary = process.env.AW_TEST_BINARY;
const fixture = JSON.parse(
  await readFile(new URL("../../../tests/fixtures/deployment.json", import.meta.url)),
);

test("Pi observes each native pre-compaction dispatch and preserves extension decisions", async () => {
  const calls = [];
  const decision = { cancel: true };
  const runner = {
    createContext: () => ({ cwd: "/work" }),
    hasHandlers: type => type === "other",
    emit(event) { calls.push(event.type); return decision; },
  };
  const original = { ...runner };
  const session = {
    agent: { subscribe: () => () => {} }, extensionRunner: runner,
    sessionManager: { getSessionId: () => "session" },
  };
  const scope = { async invoke(hook, payload) {
    calls.push(payload);
    throw new Error("observer unavailable");
  } };
  const hooks = [{ event: "compact.before", step: "record", on_error: "report", budget_ms: 1000 }];
  const bridge = installSessionBridge(session, "/work", scope, { hooks });
  try {
    assert.ok(runner.hasHandlers("session_before_compact"));
    assert.ok(runner.hasHandlers("other"));
    let selectionReads = 0;
    for (const reason of ["manual", "threshold", "overflow"]) {
      const event = { type: "session_before_compact", reason, get preparation() { selectionReads++; } };
      assert.equal(await runner.emit(event), decision);
    }
    assert.equal(selectionReads, 0);
    assert.deepEqual(calls.filter(x => typeof x === "string"), Array(3).fill("session_before_compact"));
    const reports = [calls[0], calls[2], calls[4]];
    assert.deepEqual(reports.map(x => x.compaction.trigger), ["manual", "automatic", "automatic"]);
    assert.equal(new Set(reports.map(x => x.compaction.id)).size, 3);
    assert.ok(reports.every(x => x.session_id === "session" && !("preparation" in x) && !("compaction_context" in x)));
  } finally {
    bridge.dispose();
  }
  assert.deepEqual(runner, original);
});

test("Pi requires one unambiguous native revision for an after-only subscription", async () => {
  const commits = [];
  let sessionId = "one";
  let count = 0;
  let leaf = { id: "parent" };
  let projection = true;
  const runner = {
    createContext: () => ({ cwd: "/work" }),
    hasHandlers: () => false,
    emit: event => event.type,
  };
  const session = {
    agent: { subscribe: () => () => {} }, extensionRunner: runner,
    sessionManager: {
      getSessionId: () => sessionId, getLeafId: () => leaf.id,
      getEntryCount: () => count, getLeafEntry: () => leaf,
      buildSessionProjection() {
        if (!projection) throw new Error("unavailable");
        return { entries: [{ sourceEntry: leaf, messages: [{ role: "compactionSummary", summary: "same" }] }] };
      },
    },
  };
  const scope = { async invoke(_hook, payload) {
    commits.push(payload.compaction.context_revision);
    throw new Error("observer unavailable");
  } };
  const hooks = [{ event: "compact.after", step: "record", on_error: "report", budget_ms: 1000 }];
  const bridge = installSessionBridge(session, "/work", scope, { hooks });
  const start = () => runner.emit({ type: "session_before_compact", reason: "manual" });
  const done = () => runner.emit({ type: "session_compact", reason: "manual", compactionEntry: { summary: "same" } });
  const append = () => {
    leaf = { id: String(++count), parentId: leaf.id, type: "compaction", summary: "same" };
  };
  try {
    await start();
    await start();
    append();
    await done();
    await done();
    await start();
    await runner.emit({ type: "session_compact_failed" });
    append();
    await done();
    await start();
    sessionId = "two";
    append();
    await done();
    await start();
    append();
    append();
    await done();
    await start();
    append();
    projection = false;
    await done();
    assert.deepEqual(commits, []);
    projection = true;
    await start();
    append();
    assert.equal(await done(), "session_compact");
    await done();
    assert.deepEqual(commits, [leaf.id]);
  } finally {
    bridge.dispose();
  }
});

test("Pi snapshots only authorized selected messages and skips unavailable content", async () => {
  const reports = [];
  const runner = {
    createContext: () => ({ cwd: "/work" }),
    hasHandlers: () => false,
    emit() { return { cancel: true }; },
  };
  const session = {
    agent: { subscribe: () => () => {} }, extensionRunner: runner,
    sessionManager: { getSessionId: () => "session" },
  };
  const scope = { async invoke(_hook, payload) {
    reports.push(payload);
    return { code: 0, stdout: Buffer.alloc(0) };
  } };
  const hook = { event: "compact.before", step: "save", on_error: "report",
    include_compaction_context: true, budget_ms: 1000 };
  const bridge = installSessionBridge(session, "/work", scope, { hooks: [hook] });
  const emit = (messagesToSummarize, turnPrefixMessages = []) => runner.emit({
    type: "session_before_compact", reason: "manual", branchEntries: ["outside selection"],
    preparation: { messagesToSummarize, turnPrefixMessages, previousSummary: "previous" },
  });
  try {
    const user = { role: "user", content: "before" };
    const prefix = { role: "assistant", content: [{ type: "text", text: "prefix" }] };
    const result = emit([user], [prefix]);
    user.content = "after";
    assert.deepEqual(await result, { cancel: true });
    assert.deepEqual(reports.shift().compaction_context, {
      scope: "selected", messages: [{ role: "user", content: "before" }, prefix],
    });
    const cycle = {};
    cycle.loop = cycle;
    for (const invalid of [[], [null], [cycle], Array(4097).fill({}),
        [{ text: "界".repeat(90000) }], [{ counter: 1n }]]) {
      assert.deepEqual(await emit(invalid), { cancel: true });
      const report = reports.shift();
      assert.equal(report.compaction.trigger, "manual");
      assert.ok(!Object.hasOwn(report, "compaction_context"));
    }
  } finally {
    bridge.dispose();
  }
});

test("a Pi session start reaches its admitted Scope without a tool", async () => {
  const observed = [];
  const scope = { async invoke(hook, payload) {
    observed.push([hook.step, payload]);
    return { code: 0, stdout: Buffer.alloc(0) };
  } };
  const hook = { event: "session.start", step: "record", on_error: "report", budget_ms: 1000 };
  const session = {
    agent: { subscribe: () => () => {} },
    extensionRunner: { createContext: () => ({ cwd: "/work" }) },
    sessionManager: { getSessionId: () => "pi-session" },
  };
  const bridge = installSessionBridge(session, "/work", scope, { hooks: [hook] });
  try {
    await bridge.sessionStart();
    assert.equal(observed.length, 1);
    const [[step, payload]] = observed;
    assert.equal(step, "record");
    assert.equal(payload.event, "session.start");
    assert.equal(payload.session_id, "pi-session");
    assert.ok(payload.session_epoch);
  } finally {
    bridge.dispose();
  }
});

test("an explicit empty Pi subscription keeps native callbacks without validating a tool scope", async (t) => {
  const calls = [];
  const agent = {
    subscribe: () => () => {},
    beforeToolCall() { calls.push("before"); },
    afterToolCall() { calls.push("after"); },
  };
  const scope = {
    checkExecution() {},
    async validate() { calls.push("validate"); },
  };
  const bridge = installSessionBridge({
    agent, sessionManager: { getSessionId: () => "session" },
    extensionRunner: { createContext: () => ({ cwd: "/work" }) },
  }, "/work", scope, { explicit_hooks: true, hooks: [] });
  t.after(() => bridge.dispose());
  const context = { toolCall: { id: "call", name: "read" }, args: {}, result: {} };
  await agent.beforeToolCall(context);
  await agent.afterToolCall(context);
  assert.deepEqual(calls, ["before", "after"]);
});

test("a worker adopts both text fields from the snapshot sent for masking", async (t) => {
  const raw = "line with a private value";
  const masked = "line with a [mask]";
  const native = {
    content: [{ type: "text", text: raw }],
    structuredContent: { output: raw, lines: 1 },
    details: { source: { format: "plain" } },
    extra: { count: 1 },
  };
  const expected = structuredClone(native);
  expected.content[0].text = masked;
  expected.structuredContent.output = masked;
  const scope = {
    checkExecution() {}, async register() {}, async validate() {}, async finish() {},
    invocations: new Map(), invocationLimit: 4,
    async invoke(_hook, payload) {
      assert.deepEqual(payload.tool_call.input, { aw_input_omitted: true });
      // The tool can still write its own objects while the callback is in flight.
      native.content[0].text = "later content";
      native.structuredContent.output = "later output";
      native.details.source.format = "changed during scan";
      native.extra.count++;
      native.newField = "added during scan";
      await Promise.resolve();
      const replacement = structuredClone(payload.tool_response);
      replacement.content[0].text = masked;
      replacement.structuredContent.output = masked;
      return { code: 0, stdout: Buffer.from(JSON.stringify({ aw_replacement: replacement })) };
    },
  };
  let observed;
  const agent = { subscribe: () => () => {}, processEvents(event) { observed = event.result; } };
  const bridge = installSessionBridge({
    agent, sessionManager: { getSessionId: () => "session" },
    extensionRunner: { createContext: () => ({ cwd: "/work" }) },
  }, "/work", scope, {
    replacement_step: "mask",
    hooks: [{ event: "tool.after", step: "mask", on_error: "report", budget_ms: 1000, optional_tool_input: true }],
  });
  t.after(() => bridge.dispose());
  const block = { type: "toolCall", id: "call", name: "bash", arguments: {} };
  const stream = bridge.model(async () => ({
    result: async () => ({ content: [block], stopReason: "toolUse" }),
  }));
  const { content: [toolCall] } = await (await stream()).result();
  const args = { content: "x".repeat(1024 * 1024) };
  const context = { toolCall, args, result: native, isError: false };
  await agent.beforeToolCall(context);
  const result = await agent.afterToolCall(context);
  assert.equal(result.content[0].text, masked);
  assert.deepEqual(result.structuredContent, { output: masked, lines: 1 });
  assert.deepEqual(result.details, expected.details);
  // Pi's merge keeps extra execute fields and falls back on nullish overrides.
  const delivered = { ...native, content: result.content, details: result.details ?? native.details };
  await agent.processEvents({ type: "tool_execution_end", toolCallId: toolCall.id, result: delivered });
  assert.deepEqual(observed, expected);
  assert.equal(native.details.source.format, "changed during scan");
  assert.equal(native.content[0].text, "later content");
  assert.equal(native.structuredContent.output, "later output");
});

test("strict output follows the release range shared with managed launch", () => {
  for (const [version, coreVersion, admitted] of [
    ["0.84.2", "0.84.2", true],
    ["1.3.0", "1.3.0", true],
    ["1.5.2", "1.5.2", true],
    ["0.84.1", "0.84.1", false],
    ["1.5.3", "1.5.3", false],
    ["1.5.2", "1.5.1", false],
    ["1.5.2-rc.1", "1.5.2-rc.1", false],
    ["01.5.2", "01.5.2", false],
  ])
    assert.equal(
      strictOutputRelease({ version, coreVersion }),
      admitted,
      `${version}:${coreVersion}`,
    );
});

test("worker capabilities follow the seams the loaded worker provides", () => {
  for (const version of ["0.84.2", "1.3.0", "1.5.2"]) {
    assert(approvalRelease({ version, coreVersion: version }));
    assert(!approvalRelease({ version, coreVersion: "1.5.1" }));
  }
  assert(!approvalRelease({ version: "1.4.0", coreVersion: "1.4.0" }));
  const runWorker = { runWorker() {} };
  const strict = workerBinding({ worker: runWorker, inputEnabled: true, strictOutput: true });
  assert.deepEqual(
    { ...strict.capabilities, events: undefined, failure_actions: undefined },
    { ...piProfile, post_permission: true, events: undefined, failure_actions: undefined },
  );
  assert.deepEqual(Object.keys(strict.capabilities.events).sort(), [
    "compact.before",
    "input.submit",
    "session.end",
    "session.start",
    "tool.after",
    "tool.before",
    "turn.stop",
  ]);
  assert.deepEqual(strict.capabilities.events["turn.stop"], ["observe"]);
  assert.deepEqual(strict.capabilities.failure_actions, {
    "tool.after": ["withhold_result"],
  });
  assert.equal(strict.startup.strict_output_supported, true);

  for (const [version, coreVersion, expected] of [
    ["1.3.0", "1.3.0", ["observe"]],
    ["1.3.0", "1.5.2", undefined],
    ["0.84.2", "0.84.2", undefined],
  ]) {
    const installed = { version, coreVersion };
    const binding = workerBinding({ worker: runWorker, installed });
    assert.deepEqual(binding.capabilities.events["compact.after"], expected);
  }

  // An unverified release keeps tool Hooks but cannot claim withheld results.
  const plain = workerBinding({ worker: runWorker, inputEnabled: false, strictOutput: false });
  assert.equal(plain.capabilities.failure_actions, undefined);
  assert.equal(plain.capabilities.events["input.submit"], undefined);
  assert.equal(
    plain.install({ hooks: [{ event: "input.submit", step: "s", on_error: "block", budget_ms: 1000 }] }),
    false,
  );

  assert.throws(
    () => workerBinding({ worker: { run() {}, runWorker() {} }, inputEnabled: true, strictOutput: true }),
    /runWorker factory/,
  );
});

test("package engines.node matches canonical Pi runtime Node requirement", async () => {
  const pkg = JSON.parse(await readFile(new URL("../package.json", import.meta.url), "utf8"));
  const entrypoint = await readFile(
    new URL("../../../../crates/aw-adapter/native/pi/entrypoint.mjs", import.meta.url),
    "utf8",
  );
  assert.equal(pkg.engines?.node, ">=22.19.0");
  assert.match(entrypoint, /AW Pi requires Node\.js >=22\.19\.0/);
});

test(
  "a pi-worker-hooks descriptor selects wiring before any Pi package is loaded",
  { skip: !binary },
  async (t) => {
    const root = await mkdtemp("/tmp/aw-js-pi-descriptor-");
    t.after(() => rm(root, { recursive: true, force: true }));
    const configFile = `${root}/config.json`;
    const descriptorFile = `${root}/descriptor.json`;
    const application = `${root}/worker.mjs`;
    await writeFile(application, "export function createSession() {}\n");
    const document = structuredClone(fixture.configuration);
    document.spec.agents.app.adapter = "pi";
    document.spec.daemon.state_dir = `${root}/state`;
    await writeFile(configFile, JSON.stringify(document), { mode: 0o600 });
    const compile = async (profile) =>
      writeFile(
        descriptorFile,
        (
          await execute(binary, [
            "config", "descriptor", "--config", configFile,
            "--agent", "app", "--profile", profile,
          ], { timeout: 10000 })
        ).stdout,
        { mode: 0o600 },
      );
    const options = { application, configFile, descriptorFile, executable: "/missing/aw" };

    await compile("pi-worker-hooks");
    const descriptor = JSON.parse(await readFile(descriptorFile, "utf8"));
    assert.deepEqual(descriptor.profile, piProfile);
    assert.equal(descriptor.availability, "required");
    // Wiring is accepted without the parser; only the missing Pi packages remain.
    await assert.rejects(runPiWorker(options), /Cannot resolve installed @earendil-works\/pi-coding-agent/);

    await writeFile(
      descriptorFile,
      JSON.stringify({ ...descriptor, profile: { ...piProfile, version: "1.5.2" } }),
      { mode: 0o600 },
    );
    await assert.rejects(
      runPiWorker(options),
      (error) => error.code === "sdk_descriptor_profile_mismatch",
    );

    // Stub installed Pi packages to verify primary worker crash preservation on close failure.
    for (const [name, body] of [
      ["pi-coding-agent", "export class AgentSession {}\n"],
      ["pi-agent-core", "export class Agent { processEvents() {} }\n"],
    ]) {
      const dir = `${root}/node_modules/@earendil-works/${name}`;
      await mkdir(`${dir}/dist`, { recursive: true });
      await writeFile(
        `${dir}/package.json`,
        JSON.stringify({
          name: `@earendil-works/${name}`,
          version: "0.84.2",
          type: "module",
          main: "./dist/index.js",
        }),
      );
      await writeFile(`${dir}/dist/index.js`, body);
    }
    await compile("pi-worker-hooks");
    // Verify automatic defaults to false, forwards true to instance.listen, and rejects non-booleans.
    await assert.rejects(
      runPiWorker({ ...options, automatic: "yes" }),
      (error) => error.code === "invalid_automatic_option",
    );
    const okApplication = `${root}/worker-ok.mjs`;
    await writeFile(
      okApplication,
      "export function createSession() {}\nexport async function runWorker() {}\n",
    );
    const listened = [];
    const originalListen = Instance.prototype.listen;
    Instance.prototype.listen = function (opts) {
      listened.push(opts);
      return originalListen.call(this, opts);
    };
    try {
      await runPiWorker({ ...options, application: okApplication });
      await runPiWorker({ ...options, application: okApplication, automatic: true });
    } finally {
      Instance.prototype.listen = originalListen;
    }
    assert.deepEqual(listened, [{ automatic: false }, { automatic: true }]);

    // No Task snapshot exists yet. Pi can still finish text after a local
    // refusal, and a second prompt must not abort the worker.
    document.spec.events = {};
    await writeFile(configFile, JSON.stringify(document));
    await compile("pi-worker-hooks");
    const offline = `${root}/worker-offline.mjs`;
    await writeFile(offline, `
      import assert from "node:assert/strict";
      import { Agent } from "@earendil-works/pi-agent-core";
      export function createSession({ sdk, cwd }) {
        const agent = Object.assign(new Agent(), {
          subscribe: () => () => {},
          abort: () => assert.fail("unexpected native abort"),
          streamFunction: () => ({ result: () => ({
            stopReason: "toolUse", content: [{ type: "toolCall", name: "bash", arguments: {} }],
          }) }),
        });
        const session = Object.assign(new sdk.AgentSession(), {
          agent, abort() {}, dispose() {},
          sessionManager: { getCwd: () => cwd, getSessionId: () => "session" },
          extensionRunner: { createContext: () => ({ cwd }) },
          async prompt() {
            const stream = await agent.streamFunction();
            const [toolCall] = (await stream.result()).content;
            assert.equal((await agent.beforeToolCall({ toolCall, args: {} })).block, true);
            return "done";
          },
        });
        return { session };
      }
      export async function runWorker({ withSession }) {
        await withSession({}, async session => {
          assert.equal(await session.prompt(), "done");
          assert.equal(await session.prompt(), "done");
        });
      }
    `);
    await runPiWorker({ ...options, application: offline, attachTimeoutMs: 100 });

    // A permanent deployment error is diagnosed once; both prompts still reply
    // and the unverifiable tool is refused locally.
    const invalid = new AwError("sdk_protocol_version");
    const reports = t.mock.method(process.stderr, "write", () => true);
    const listen = t.mock.method(Instance.prototype, "listen", function () {
      this.lastError = invalid;
    });
    try {
      await runPiWorker({ ...options, application: offline, attachTimeoutMs: 100 });
    } finally {
      listen.mock.restore();
      reports.mock.restore();
    }
    assert.equal(reports.mock.calls.filter(call =>
      call.arguments[0] === "AW attachment degraded; cause=sdk_protocol_version\n").length, 1);

    // Stub crash preservation on close failure.
    await writeFile(
      application,
      'export function createSession() {}\nexport async function runWorker() { throw new Error("primary_worker_crash"); }\n',
    );
    await assert.rejects(runPiWorker(options), /^Error: primary_worker_crash$/);

    const originalClose = Instance.prototype.close;
    Instance.prototype.close = async function () {
      await originalClose.call(this);
      throw new Error("secondary_close_failure");
    };
    try {
      await assert.rejects(runPiWorker(options), /^Error: primary_worker_crash$/);
      await runPiWorker({ ...options, application: okApplication });
    } finally {
      Instance.prototype.close = originalClose;
    }
  },
);
