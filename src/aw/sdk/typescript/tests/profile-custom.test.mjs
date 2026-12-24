import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { createHash } from "node:crypto";
import { mkdirSync, symlinkSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import { functionCodeSha256, ProfileSource } from "../src/profile-source.mjs";
import { profileDigests } from "../src/profile-set.mjs";
import { BINARY, readProviderLog, startAwService } from "./source-mutation-fixture.mjs";
import { currentExecutionContext, SourceDenied } from "../src/sources.mjs";
import { appFixture, field, hook, installProfile, policyFixture, profile, target, toolRoutes } from "./profile-fixture.mjs";

for (const [origin, bound, availability, blocked] of [
  ["custom", true, "required", true],
  ["custom", false, "required", false],
  ["custom", true, "native_fallback", false],
  ["builtin", true, "required", false],
]) {
  test(`before activation: ${origin}, bound=${bound}, ${availability}`, async t => {
    const { entry } = appFixture(t, { "main.cjs": "exports.run = () => 1;" });
    const sdk = createRequire(entry)("profile-fixture");
    const doc = profile([target("run", { code_sha256: functionCodeSha256(sdk.run) })], { origin });
    const binding = {
      runtime: "js",
      profiles: profileDigests([doc], [doc]),
      events: { "session.start": ["observe"] },
      failure_actions: {},
    };
    const options = { resolveFrom: entry, availability };
    const source = bound
      ? await ProfileSource.probeSet([doc], options, binding)
      : await ProfileSource.probe(doc, options);
    t.after(() => source.teardown());
    source.install();
    await source.verify();
    if (blocked) assert.throws(() => sdk.run(), { code: "source_unavailable" });
    else assert.equal(sdk.run(), 1);
  });
}

test("custom sync and async functions enforce the pinned tool effects", async t => {
  const { root, entry } = appFixture(t, {
    "main.cjs": `exports.calls = [];
      exports.sync = input => { exports.calls.push(input.command); return input.command; };
      exports.async = async input => { exports.calls.push(input.command); return input.command; };`,
  });
  const sdk = createRequire(entry)("profile-fixture");
  const service = await policyFixture(t, root, toolRoutes);
  const doc = profile(["sync", "async"].map(name => target(name, {
    call: name,
    code_sha256: functionCodeSha256(sdk[name]),
    hooks: {
      "tool.before": hook(["block", "replace_input"], ["report", "block"]),
      "tool.after": hook(["replace_result"], ["report", "withhold_result"]),
    },
    fields: { tool_name: { const: "run" }, input: field("arg.0", "json"), result: field("result") },
  })), { origin: "custom" });
  const drift = structuredClone(doc);
  drift.targets[1].code_sha256 = "0".repeat(64);
  const original = sdk.sync;
  await assert.rejects(ProfileSource.probe(drift, { resolveFrom: entry }), {
    code: "source_probe_fingerprint_mismatch",
  });
  assert.equal(sdk.sync, original);
  const source = await installProfile(t, doc, { resolveFrom: entry });
  await source.activate({ endpoint: service.endpoint, target: "fixture" });
  for (const name of ["sync", "async"]) {
    await assert.rejects(async () => sdk[name]({ command: "blocked" }), SourceDenied);
    assert.equal(await sdk[name]({ command: "raw:value" }), "safe:value");
    assert.equal(await sdk[name]({ command: "replace" }), "clean");
  }
  await source.teardown();
  assert.deepEqual(sdk.calls, ["safe:value", "replace", "safe:value", "replace"]);
});

function pinnedTool(run) {
  return profile([target("run", {
    code_sha256: functionCodeSha256(run),
    hooks: { "tool.before": hook(["block"], ["report", "block"]) },
    fields: { tool_name: { const: "run" }, input: field("arg.0", "json") },
  })], { origin: "custom" });
}

test("public activation registers the custom descriptor binding", { skip: !BINARY }, async t => {
  const run = input => input.command;
  const { root, entry } = appFixture(t, { "main.cjs": `exports.run = ${run};` });
  const raw = JSON.stringify(pinnedTool(run), null, 2);
  const path = root + "/tools.json";
  writeFileSync(path, raw, { mode: 0o600 });
  const sdk = { profile_files: [{ path, sha256: createHash("sha256").update(raw).digest("hex") }] };
  const service = await startAwService(root, { observeOnly: true, sdk });
  t.after(() => service.stop());
  const configFile = root + "/aw.json";
  const descriptorFile = root + "/deployment.json";
  const { stdout } = await promisify(execFile)(BINARY, [
    "config", "descriptor", "--config", configFile, "--agent", "app",
  ], { timeout: 5000 });
  writeFileSync(descriptorFile, stdout, { mode: 0o400 });
  const source = await installProfile(t, raw, { resolveFrom: entry });
  await source.activate({ descriptorFile, configFile });
  assert.equal(createRequire(entry)("profile-fixture").run({ command: "ok" }), "ok");
  await source.teardown();
});

test("a cyclic registry retains a guarded function reference", async t => {
  function run(input) { calls.push(input.command); }
  const { root, entry, packageRoot } = appFixture(t, {
    "main.mjs": `import "./registry.mjs"; export const calls = []; export ${run}`,
    "registry.mjs": `import { run } from "./main.mjs"; export const saved = run;
      export let earlyCode;
      try { saved({command: "early"}); } catch (error) { earlyCode = error.code; }`,
  }, "./main.mjs");
  const service = await policyFixture(t, root, [
    { event: "tool.before", step: "before", on_error: "block", budget_ms: 1000 },
  ]);
  const source = await installProfile(t, pinnedTool(run), { resolveFrom: entry });
  const { saved, earlyCode } = await import(packageRoot + "/registry.mjs");
  assert.equal(earlyCode, "source_unavailable");
  await source.activate({ endpoint: service.endpoint, target: "fixture" });
  assert.throws(() => saved({ command: "blocked" }), SourceDenied);
  saved({ command: "allowed" });
  assert.deepEqual((await import(packageRoot + "/main.mjs")).calls, ["allowed"]);
  await source.teardown();
  assert.throws(() => saved({ command: "late" }), { code: "source_unavailable" });
});

test("a separate require build is checked on first use", async t => {
  const run = input => input.command;
  const { root, entry, packageRoot } = appFixture(t, {
    "main.mjs": `export const run = ${run};`,
    "other.cjs": "exports.run = function other(input) { return input.command; };",
  }, { import: "./main.mjs", require: "./other.cjs" });
  const service = await policyFixture(t, root, [
    { event: "tool.before", step: "before", on_error: "block", budget_ms: 1000 },
  ]);
  const source = await installProfile(t, pinnedTool(run), { resolveFrom: entry });
  await source.activate({ endpoint: service.endpoint, target: "fixture" });
  const sdk = await import(packageRoot + "/main.mjs");
  assert.throws(() => sdk.run({ command: "blocked" }), SourceDenied);
  const require = createRequire(entry);
  assert.equal(require.cache[require.resolve("profile-fixture")], undefined);
  assert.throws(() => require("profile-fixture"), error =>
    error.code === "source_unavailable" && error.cause?.code === "source_probe_fingerprint_mismatch");
  await source.teardown();
});

for (const dual of [false, true]) {
  test(`rejects an unwrapped import with a valid pin (require export: ${dual})`, async t => {
    const run = input => input.command;
    const exports = { import: "./main.cjs" };
    if (dual) exports.require = "./other.cjs";
    const { entry } = appFixture(t, {
      "main.cjs": `exports.run = ${run};`,
      "other.cjs": `exports.run = ${run};`,
    }, exports);
    const source = await ProfileSource.probe(pinnedTool(run), { resolveFrom: entry });
    source.install();
    await assert.rejects(source.verify(), {
      code: "source_verify_unwritable_export",
    });
    assert.equal(source.state, "closed");
  });
}

for (const call of ["sync", "async"]) {
  test(`cooperative ${call} attachment checks the live ESM owner`, {
    skip: !BINARY, timeout: 15000,
  }, async t => {
    const run = call === "sync" ? input => input.command : async input => input.command;
    const { root, entry, packageRoot } = appFixture(t, {
      "main.mjs": `const create = () => ({ run: ${run} });
        export let tools = create();
        export function reset() { tools = create(); }`,
    }, "./main.mjs");
    const service = await startAwService(root, { observeOnly: true });
    t.after(() => service.stop());
    const doc = pinnedTool(run);
    Object.assign(doc.targets[0], { qualname: "tools.run", call });
    const source = await installProfile(t, doc, { resolveFrom: entry });
    await source.activate({
      endpoint: service.endpoint, target: "app", cooperative: true, reconnectMs: 100,
    }, { waitForAttach: false });
    const sdk = await import(packageRoot + "/main.mjs");
    const cli = (...args) => promisify(execFile)(BINARY, [
      ...args, "--socket", service.endpoint,
    ], { timeout: 6000 });
    const attach = () => cli("connect", "--sdk-pid", String(process.pid));
    // A synchronous call can block the owner thread while the worker awaits Ready.
    const attaching = attach();
    assert.equal(await sdk.tools.run({ command: "allow" }), "allow");
    const { application_id } = JSON.parse((await attaching).stdout);
    sdk.reset();
    const refused = error => {
      const { result } = JSON.parse(error.stdout);
      assert.equal(result.state, "failed");
      assert.equal(result.error, "source_verify_unwritable_export");
      return true;
    };
    await assert.rejects(attach(), refused);
    await cli("disconnect", "--sdk-instance", application_id);
    await assert.rejects(attach(), refused);
  });
}

for (const requireSessionField of [false, true]) {
  test(`cooperative acquisition preserves mapped identity (required session: ${requireSessionField})`, {
    skip: !BINARY, timeout: 15000,
  }, async t => {
    const { root, entry } = appFixture(t, {
      "main.cjs": "exports.run = async (input, host, operation) => operation();",
    });
    const app = createRequire(entry)("profile-fixture");
    const service = await startAwService(root, { observeOnly: true });
    t.after(() => service.stop());
    const doc = pinnedTool(app.run);
    doc.targets[0].call = "async";
    Object.assign(doc.targets[0].fields, {
      session_id: field("arg.1.session"),
      call_id: field("arg.1.call"),
      tool_name: field("arg.1.name"),
    });
    const source = await installProfile(t, doc, { resolveFrom: entry, requireSessionField });
    await source.activate({
      endpoint: service.endpoint, target: "app", cooperative: true, reconnectMs: 100,
    }, { waitForAttach: false });
    await promisify(execFile)(BINARY, [
      "connect", "--sdk-pid", String(process.pid), "--socket", service.endpoint,
    ], { timeout: 6000 });

    const original = { session: "a", call: "one", name: "run" };
    for (const change of [{ session: "b", call: "two" }, { call: "two" }, { session: "b" }, { name: "other" }]) {
      const host = { ...original };
      const pending = app.run({}, host, assert.fail);
      Object.assign(host, change);
      await assert.rejects(pending, { code: "source_input_mutated" });
    }
    assert.deepEqual(readProviderLog(service.logPath), []);
    const seen = await app.run({}, original, currentExecutionContext);
    assert.equal(seen.sessionId, original.session);
    assert.equal(seen.callId, original.call);
    assert.equal(seen.toolName, original.name);
    assert.equal(readProviderLog(service.logPath).length, 1);
    assert.equal(currentExecutionContext(), undefined);
    await source.teardown();
  });
}

test("activation rechecks live exports changed after verification", async t => {
  const run = input => input.command;
  const { entry, packageRoot } = appFixture(t, {
    "main.mjs": `export let run = ${run}; export function change() { run = () => 0; }`,
  }, "./main.mjs");
  const source = await installProfile(t, pinnedTool(run), { resolveFrom: entry });
  (await import(packageRoot + "/main.mjs")).change();
  await assert.rejects(source.activate({ endpoint: "/unused", target: "fixture" }), {
    code: "source_probe_fingerprint_mismatch",
  });
});

test("same-package ESM callers enforce the declared export before side effects", async t => {
  const calls = [];
  const run = input => calls.push(input.command);
  const { root, entry, packageRoot } = appFixture(t, {
    "main.mjs": `export const calls = []; export const run = ${run};`,
    "caller.mjs": 'import { run } from "./main.mjs"; export const call = command => run({ command });',
  }, "./main.mjs");
  const service = await policyFixture(t, root, [
    { event: "tool.before", step: "before", on_error: "block", budget_ms: 1000 },
  ]);
  const source = await installProfile(t, pinnedTool(run), { resolveFrom: entry });
  await source.activate({ endpoint: service.endpoint, target: "fixture" });
  const { call } = await import(packageRoot + "/caller.mjs");
  const sdk = await import(packageRoot + "/main.mjs");
  assert.throws(() => call("blocked"), SourceDenied);
  assert.throws(() => sdk.run({ command: "blocked" }), SourceDenied);
  call("allowed");
  assert.deepEqual(sdk.calls, ["allowed"]);
  assert.equal(service.events().length, 3);
  await source.teardown();
});

for (const [request, exports, interop = false] of [
  ["#tools", "./main.mjs"],
  ["./main.mjs", { import: "./main.mjs" }],
  ["alias", "./main.mjs"],
  ["#tools", { import: "./main.mjs" }, true],
]) {
  test(`require(${request}) cannot expose the raw ESM function (interop: ${interop})`, async t => {
    const run = input => calls.push(input.command);
    const { root, entry, packageRoot } = appFixture(t, {
      "package.json": JSON.stringify({
        name: "profile-fixture", version: "1.5.2", exports,
        imports: { "#tools": "./main.mjs" },
      }),
      "main.mjs": `export const calls = []; export const run = ${run};
        ${interop ? 'const api = { run }; export { api as "module.exports" };' : ""}`,
      "caller.cjs": `exports.call = input => require("${request}").run(input);`,
    });
    if (request === "alias") symlinkSync(packageRoot, root + "/node_modules/alias");
    const service = await policyFixture(t, root, [
      { event: "tool.before", step: "before", on_error: "block", budget_ms: 1000 },
    ]);
    const source = await installProfile(t, pinnedTool(run), { resolveFrom: entry });
    await source.activate({ endpoint: service.endpoint, target: "fixture" });
    const sdk = await import(packageRoot + "/main.mjs");
    const caller = createRequire(entry)(packageRoot + "/caller.cjs");
    assert.throws(() => sdk.run({ command: "blocked" }), SourceDenied);
    assert.throws(() => caller.call({ command: "blocked" }), {
      code: interop ? "source_verify_unwritable_export" : "source_unavailable",
    });
    assert.deepEqual(sdk.calls, []);
    await source.teardown();
  });
}

test("only custom file pins depend on JSON formatting", () => {
  const doc = profile([target("run")]);
  const digest = input => profileDigests([input], [doc])[doc.id];
  const text = JSON.stringify(doc, null, 2);
  assert.equal(digest(text), digest(doc));
  assert.equal(digest(Buffer.from(text)), digest(doc));

  doc.origin = "custom";
  const raw = JSON.stringify(doc, null, 2);
  const expected = createHash("sha256").update(raw).digest("hex");
  assert.equal(digest(raw), expected);
  assert.equal(digest(Buffer.from(raw)), expected);
});

test("teardown during an ESM initializer prevents the next import", { timeout: 5000 }, async t => {
  const run = () => 42;
  const { entry, packageRoot } = appFixture(t, {
    "gate.mjs": `export const started = Promise.withResolvers();
      export const release = Promise.withResolvers();
      export const calls = [];`,
    "first.mjs": `import { started, release } from "./gate.mjs";
      started.resolve(); await release.promise; export const run = ${run};`,
    "second.mjs": `import { calls } from "./gate.mjs";
      calls.push("second"); export const run = ${run};`,
  }, { ".": "./first.mjs", "./second": "./second.mjs" });
  const gate = await import(packageRoot + "/gate.mjs");
  const pin = functionCodeSha256(run);
  const doc = profile([
    target("run", { code_sha256: pin }),
    target("run", { id: "other", module: "profile-fixture/second", code_sha256: pin }),
  ], { origin: "custom" });
  const source = await ProfileSource.probe(doc, { resolveFrom: entry });
  source.install();
  const verifying = assert.rejects(source.verify(), { code: "source_unavailable" });
  await gate.started.promise;
  const closing = source.teardown();
  gate.release.resolve();
  await Promise.all([verifying, closing]);
  assert.equal(source.state, "closed");
  assert.deepEqual(gate.calls, []);
});

test("teardown between packages leaves restored CommonJS exports untouched", async t => {
  const { root, entry } = appFixture(t, { "main.cjs": "exports.run = () => 1;" });
  const dir = root + "/node_modules/second";
  mkdirSync(dir);
  writeFileSync(dir + "/package.json", JSON.stringify({
    name: "second", version: "1.5.2", main: "main.cjs",
  }));
  writeFileSync(dir + "/main.cjs", "exports.run = () => 42;");
  const require = createRequire(entry);
  const cached = require("second");
  const original = cached.run;
  const second = profile([
    target("run", { module: "second", code_sha256: functionCodeSha256(original) }),
  ], { id: "second", origin: "custom", package: { name: "second", versions: "==1.5.2" } });
  const source = await ProfileSource.probeSet([profile([target("run")]), second], {
    resolveFrom: entry,
  });
  source.install();
  assert.notEqual(require("second").run, original);
  // Verification yields between owners even when the first package is already loaded.
  const verifying = assert.rejects(source.verify(), { code: "source_unavailable" });
  await source.teardown();
  await verifying;
  assert.equal(cached.run, original);
});

test("a CommonJS initializer can close the source before the next ESM target loads", async t => {
  const run = () => 42;
  const { entry, packageRoot } = appFixture(t, {
    "gate.cjs": "exports.loaded = false;",
    "main.cjs": `require("./gate.cjs").close(); exports.run = ${run};`,
    "main.mjs": `import gate from "./gate.cjs"; gate.loaded = true; export const run = ${run};`,
  }, { ".": { require: "./main.cjs" }, "./next": "./main.mjs" });
  const gate = createRequire(entry)(packageRoot + "/gate.cjs");
  const doc = pinnedTool(run);
  doc.targets.push({ ...doc.targets[0], id: "next", module: "profile-fixture/next" });
  const source = await ProfileSource.probe(doc, { resolveFrom: entry });
  gate.close = () => { gate.closing = source.teardown(); };
  source.install();
  await assert.rejects(source.verify(), { code: "source_unavailable" });
  await gate.closing;
  assert.equal(source.state, "closed");
  assert.equal(gate.loaded, false);
});

test("a required session field binds an async call to its entry identity", async t => {
  const { root, entry } = appFixture(t, {
    "main.cjs": `exports.entered = [];
      exports.run = async (input, host) => { exports.entered.push(host.session); return input; };`,
  });
  const app = createRequire(entry)("profile-fixture");
  const doc = pinnedTool(app.run);
  const options = { resolveFrom: entry, requireSessionField: true,
    resolveSessionId: () => "A", sessionStorage: { getStore: () => "A" } };
  await assert.rejects(ProfileSource.probe(doc, { ...options, requireSessionField: "true" }), {
    code: "source_profile_invalid",
  });
  await assert.rejects(ProfileSource.probe(doc, options), { code: "source_field_unavailable" });
  doc.targets[0].fields.session_id = field("arg.1.session");
  doc.targets[0].call = "async";
  const service = await policyFixture(t, root, [
    { event: "tool.before", step: "gate", on_error: "block", budget_ms: 1000 },
  ]);
  const source = await installProfile(t, doc, options);
  await source.activate({ endpoint: service.endpoint, target: "fixture", sessionId: "A" });
  for (const session of [null, undefined, 1, " "]) {
    await assert.rejects(app.run({}, { session }), { code: "source_invalid_identity" });
  }
  const host = { session: "A" };
  const pending = app.run({}, host);
  host.session = "B";
  await assert.rejects(pending, { code: "source_input_mutated" });
  assert.deepEqual(app.entered, []);
  const before = service.events().filter(event => event.event === "tool.before");
  assert.deepEqual(before.map(event => event.session_id), ["A"]);
  await app.run({}, host);
  assert.deepEqual(app.entered, ["B"]);
  await source.teardown();
});

for (const requireSessionField of [false, true]) {
  test(`first iterator read keeps the entry identity (required session: ${requireSessionField})`, async t => {
    const { root, entry } = appFixture(t, {
      "main.cjs": "exports.run = async function* (input, host, operation) { yield operation(); };",
    });
    const app = createRequire(entry)("profile-fixture");
    const doc = pinnedTool(app.run);
    doc.targets[0].call = "async_iter";
    Object.assign(doc.targets[0].fields, {
      session_id: field("arg.1.session"),
      call_id: field("arg.1.call"),
      tool_name: field("arg.1.name"),
    });
    const service = await policyFixture(t, root, [
      { event: "tool.before", step: "gate", on_error: "block", budget_ms: 1000 },
    ]);
    const source = await installProfile(t, doc, { resolveFrom: entry, requireSessionField });
    await source.activate({ endpoint: service.endpoint, target: "fixture" });
    const original = { session: "a", call: "one", name: "run" };
    for (const key of ["call", "name"]) {
      const host = { ...original };
      const pending = app.run({}, host, () => assert.fail("changed tool ran")).next();
      host[key] = "changed";
      await assert.rejects(pending, { code: "source_input_mutated" });
    }
    assert.deepEqual(service.events(), []);
    const stream = app.run({}, original, currentExecutionContext);
    assert.equal((await stream.next()).value.callId, "one");
    await stream.return();
    await source.teardown();
  });
}

test("a lazy iterator binds the host session before its first next()", async t => {
  const { root, entry } = appFixture(t, {
    "main.cjs": `exports.entered = [];
      exports.run = async function* (input, host) { exports.entered.push(host.session); yield input; };`,
  });
  const app = createRequire(entry)("profile-fixture");
  const doc = pinnedTool(app.run);
  doc.targets[0].call = "async_iter";
  doc.targets[0].fields.session_id = field("arg.1.session");
  doc.targets[0].fields.call_id = field("arg.1.call");
  const service = await policyFixture(t, root, [
    { event: "tool.before", step: "gate", on_error: "block", budget_ms: 1000 },
  ]);
  const source = await installProfile(t, doc, { resolveFrom: entry, requireSessionField: true });
  await source.activate({ endpoint: service.endpoint, target: "fixture" });
  const host = { session: "A" };
  const changedCall = app.run({}, host);
  host.call = "late";
  await assert.rejects(changedCall.next(), { code: "source_input_mutated" });
  const stream = app.run({}, host);
  host.session = "B";
  await assert.rejects(stream.next(), { code: "source_input_mutated" });
  const before = service.events().filter(event => event.event === "tool.before");
  assert.deepEqual(before.map(event => event.session_id), ["A"]);
  assert.deepEqual(app.entered, []);
  await source.teardown();
});
