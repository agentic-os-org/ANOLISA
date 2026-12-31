import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import Module from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";

const adapter = new URL("../src/session.mjs", import.meta.url).href;
const preload = `
  import assert from "node:assert/strict";
  import { AsyncLocalStorage } from "node:async_hooks";
  import { installQoderSessionDispatch } from ${JSON.stringify(adapter)};
  const config = {
    runtimeSha256: process.env.TEST_DIGEST,
    launcher: process.env.TEST_LAUNCHER && JSON.parse(process.env.TEST_LAUNCHER),
  };
  assert.throws(() => installQoderSessionDispatch({...config, resolve() {}}), /dispatch unavailable/);
  globalThis.outside = new AsyncLocalStorage();
  globalThis.control = installQoderSessionDispatch(config);
  assert.equal(control.loaded, false);
  assert.throws(() => control.bind("early", {run(){}, close(){}}), /dispatch unavailable/);
  assert.throws(() => installQoderSessionDispatch(config), /dispatch unavailable/);
`;

const runtime = `
  import assert from "node:assert/strict";
  import { createRequire } from "node:module";
  import hooks, { AsyncLocalStorage, executionAsyncId } from "node:async_hooks";
  assert.equal(hooks.AsyncLocalStorage, AsyncLocalStorage);
  assert.equal(hooks.executionAsyncId, executionAsyncId);
  assert(control.loaded);
  const require = createRequire(import.meta.url);
  for (const name of ["async_hooks", "node:async_hooks"])
    assert.equal(require(name).AsyncLocalStorage, outside.constructor);
  const route = new AsyncLocalStorage();
  const unrelated = new AsyncLocalStorage();
  const current = new outside.constructor();
  const active = (key) => {
    let closed = false;
    return {
      run(fn) {
        if (closed) throw Error("revoked");
        return current.run(key, fn);
      },
      close() { closed = true; },
    };
  };
  const a = active("A"), b = active("B");
  const releaseA = control.bind("one", a);
  const releaseB = control.bind("two", b);
  for (const id of ["one", "", "   ", null, String.fromCharCode(0), String.fromCharCode(0xd800)])
    assert.throws(() => control.bind(id, b), /dispatch unavailable/);
  assert.throws(() => control.bind("invalid", {}), /dispatch unavailable/);
  assert.equal(outside.run("one", () => current.getStore()), undefined);
  assert.equal(unrelated.run("logging", () => 7), 7);
  let seen = 0;
  const calls = ["one", "two"].map((id, index) => route.run(id, async (value) => {
    const expected = index ? "B" : "A";
    assert.equal(current.getStore(), expected);
    assert.equal(value, id);
    await Promise.resolve();
    assert.equal(route.getStore(), id);
    assert.equal(current.getStore(), expected);
    assert.equal(unrelated.run("one", () => current.getStore()), expected);
    seen++;
    return id;
  }, id));
  assert.equal(control.active, 2);
  assert.throws(releaseA, /dispatch busy/);
  assert.throws(() => control.close(), /dispatch busy/);
  assert.deepEqual(await Promise.all(calls), ["one", "two"]);
  assert.equal(current.getStore(), undefined);
  assert.equal(control.active, 0);
  await assert.rejects(route.run("one", () => { throw Error("native"); }), /native/);
  a.close();
  await assert.rejects(route.run("one", () => seen++), /revoked/);
  releaseA();
  for (const id of ["one", "unknown", undefined])
    await assert.rejects(route.run(id, () => seen++), /dispatch unavailable/);
  const again = control.bind("one", active("new"));
  releaseA();
  assert.equal(await route.run("one", () => current.getStore()), "new");
  again();
  releaseB();
  let retained;
  const stop = control.bind("probe", { run(fn) { retained = fn; }, close() {} });
  await route.run("probe", () => seen++);
  assert.throws(retained, /dispatch unavailable/);
  stop();
  const finish = control.bind("probe", { run(fn) {
    const result = fn();
    assert.throws(fn, /dispatch unavailable/);
    return result;
  }, close() {} });
  await route.run("probe", () => seen++);
  finish();
  control.close();
  control.close();
  assert(!control.loaded);
  assert.throws(() => control.bind("late", a), /dispatch unavailable/);
  await assert.rejects(route.run("one", () => seen++), /dispatch unavailable/);
  assert.equal(seen, 3);
`;

function digest(source) {
  return createHash("sha256").update(source).digest("hex");
}

function launch(t, source, { cn, wrap, wrongDigest, parent, fault } = {}) {
  const root = mkdtempSync(join(tmpdir(), "aw-session-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  function worker(name) {
    const dir = join(root, "node_modules", name, "dist", "_worker");
    mkdirSync(dir, { recursive: true });
    const path = join(dir, parent ? "host.mjs" : "qoder-worker-runtime.obf.mjs");
    writeFileSync(path, source);
    return path;
  }
  const globalPath = worker("@qoder-ai/qoder-agent-sdk");
  const cnPath = worker("@qodercn-ai/qodercn-agent-sdk");
  const runtimePath = cn ? cnPath : globalPath;
  const init = join(root, "init.mjs");
  writeFileSync(init, preload);
  const env = { TEST_DIGEST: wrongDigest ? "0".repeat(64) : digest(source) };
  let entry = runtimePath, args = ["--import", init];
  if (wrap) {
    entry = join(root, "launch daemon.mjs");
    const url = pathToFileURL(fault === "other" ? cnPath : runtimePath).href;
    const launcher = `await import(${JSON.stringify(pathToFileURL(init).href)});\n` +
      (fault === "missing" ? "" : `await import(${JSON.stringify(url + (fault === "query" ? "?copy" : ""))});`) +
      `if (!control.loaded) console.log("unavailable");`;
    writeFileSync(entry, launcher);
    env.TEST_LAUNCHER = JSON.stringify({
      path: fault === "path" ? init : entry,
      sha256: fault === "digest" ? "0".repeat(64) : digest(launcher),
      runtimePath,
    });
    if (fault === "late") args = [];
    if (fault === "cached") args.unshift("--import", runtimePath);
  }
  return spawnSync(process.execPath, [...args, entry], { env, timeout: 5000, encoding: "utf8" });
}

const dispatchTest = Module.registerHooks ? test : test.skip;
if (!Module.registerHooks) {
  test("older Node versions report the missing preload API on install", async () => {
    const { installQoderSessionDispatch } = await import(adapter);
    assert.throws(() => installQoderSessionDispatch({ runtimeSha256: digest(runtime) }),
      /requires module.registerHooks/);
  });
}

dispatchTest("both packaged workers verify each dispatch and drain on direct and wrapped launch", t => {
  for (const cn of [false, true]) {
    for (const wrap of [false, true]) {
      const result = launch(t, runtime, { cn, wrap });
      assert.equal(result.status, 0, result.stderr);
    }
  }
});

dispatchTest("the launcher and worker must match the verified entry", t => {
  for (const fault of ["path", "digest", "late", "other", "query"]) {
    const result = launch(t, 'import "node:async_hooks"; console.log("executed");', { wrap: true, fault });
    assert.equal(result.status, 1, fault);
    assert.match(result.stderr, /dispatch unavailable/, fault);
    assert.equal(result.stdout, "", fault);
  }
});

dispatchTest("missing, cached or unsupported worker imports cannot admit sessions", t => {
  for (const fault of ["missing", "cached", "unsupported"]) {
    const result = launch(t, "", { wrap: true, fault });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), "unavailable");
  }
});

dispatchTest("wrong entry and unknown builds fail before execution", t => {
  for (const options of [{parent:true}, {wrongDigest:true}, {cn:true, wrap:true, wrongDigest:true}]) {
    const result = launch(t, 'import "node:async_hooks"; console.log("executed");', options);
    assert.equal(result.status, 1);
    assert.match(result.stderr, /dispatch unavailable/);
    assert.equal(result.stdout, "");
  }
});
