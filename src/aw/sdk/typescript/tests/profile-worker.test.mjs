import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { existsSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { text } from "node:stream/consumers";
import test from "node:test";
import { Worker } from "node:worker_threads";
import { ProfileSource } from "../src/profile-source.mjs";
import {
  appFixture,
  policyFixture,
  profile,
  target,
} from "./profile-fixture.mjs";

async function fixture(t, hooks = []) {
  const { root, entry } = appFixture(t, {
    "main.cjs": `exports.sync = () => 1;
      exports.run = async fn => fn();
      exports.stream = async function* () { yield 1; yield 2; };`,
  });
  const { endpoint } = await policyFixture(t, root, hooks);
  const document = profile([
    target("sync"),
    target("run", { call: "async" }),
    target("stream", { call: "async_iter" }),
  ]);
  const connection = { endpoint, target: "fixture", cooperative: true };
  return { root, entry, document, connection };
}

async function install(t) {
  const { entry, document, connection } = await fixture(t);
  const source = await ProfileSource.probe(document, { resolveFrom: entry });
  await source.install().verify();
  return { source, connection, app: createRequire(entry)("profile-fixture") };
}

function dropReply(t, stage) {
  const hit = Promise.withResolvers();
  const post = Worker.prototype.postMessage;
  t.mock.method(Worker.prototype, "postMessage", function (request, ports) {
    if (request.operation !== stage) return post.call(this, request, ports);
    const { port } = request;
    port.start(); // Consume cancellation without sending a reply.
    t.after(() => port.close());
    hit.resolve({ closed: once(port, "close"), exited: once(this, "exit") });
  });
  return hit.promise;
}

for (const cancel of [true, false]) {
  test(
    `missing prepare reply settles on ${cancel ? "teardown" : "activation timeout"}`,
    { timeout: 5000 },
    async (t) => {
      const { source, connection } = await install(t);
      const hit = dropReply(t, "prepare");
      const activation = assert.rejects(
        source.activate({ ...connection, timeoutMs: cancel ? 10000 : 200 }),
        { code: "source_unavailable" },
      );
      const { closed, exited } = await hit;
      if (!cancel) await activation;
      // The Worker can still confirm close even if prepare lost its reply.
      await source.teardown(2000);
      await Promise.all([activation, closed, exited]);
      assert.equal(source.state, "closed");
    },
  );
}

test(
  "a lost release reply does not stop an admitted stream or hide cleanup failure",
  { timeout: 5000 },
  async (t) => {
    const { source, connection, app } = await install(t);
    await source.activate(connection);
    const stream = app.stream();
    assert.equal((await stream.next()).value, 1);
    const schedule = globalThis.setTimeout;
    t.mock.method(globalThis, "setTimeout", (fn, ms, ...args) =>
      schedule(fn, ms === 60_000 ? 100 : ms, ...args),
    );
    const hit = dropReply(t, "release");
    assert.equal(await app.run(() => 42), 42);
    const { closed, exited } = await hit;
    const unconfirmed = { code: "source_cleanup_unconfirmed" };
    await assert.rejects(source.teardown(20), unconfirmed);
    await closed;
    assert.equal(source.state, "draining");
    assert.equal((await stream.next()).value, 2);
    await stream.return();
    await assert.rejects(source.teardown(2000), unconfirmed);
    await exited;
    assert.equal(source.state, "closed");
    await assert.rejects(source.teardown(), unconfirmed);
  },
);

test(
  "release errors preserve the native result, exception and cancellation",
  { timeout: 5000 },
  async (t) => {
    const { source, connection, app } = await install(t);
    await source.activate(connection);
    const post = Worker.prototype.postMessage;
    let releases = 0;
    t.mock.method(Worker.prototype, "postMessage", function (request, ports) {
      if (request.operation !== "release")
        return post.call(this, request, ports);
      if (++releases === 1) throw new Error("send failed");
      request.port.postMessage({
        error: { code: "source_cleanup_unconfirmed" },
      });
      request.port.close();
    });
    let calls = 0;
    assert.equal(await app.run(() => ++calls), 1);
    const native = new Error("native");
    await assert.rejects(
      app.run(() => {
        calls++;
        throw native;
      }),
      (e) => e === native,
    );
    const controller = new AbortController();
    await assert.rejects(
      app.run(
        () => {
          calls++;
          controller.abort();
        },
        { signal: controller.signal },
      ),
      (e) => e === controller.signal.reason,
    );
    assert.equal(calls, 3);
    await assert.rejects(source.teardown(), {
      code: "source_cleanup_unconfirmed",
    });
    assert.equal(releases, 3);
  },
);

for (const mode of ["natural exit", "explicit exit", "closed stderr"]) {
  test(
    `a Worker release failure preserves the exit status with ${mode}`,
    { timeout: 5000 },
    async (t) => {
      const preload = new URL("../src/profile-preload.mjs", import.meta.url);
      const { root, entry, document, connection } = await fixture(t, [
        { event: "session.start", step: "record", budget_ms: 1000 },
      ]);
      const bootstrap = join(root, "bootstrap.json");
      writeFileSync(bootstrap, JSON.stringify({ profile: document, ...connection }), {
        mode: 0o600,
      });
      writeFileSync(
        entry,
        `
        import { unlinkSync } from "node:fs";
        import { createRequire } from "node:module";
        import { setTimeout as delay } from "node:timers/promises";
        import { preloadedProfileSource as source } from "${preload}";
        const app = createRequire(import.meta.url)("profile-fixture");
        const result = await app.run(() => {
          unlinkSync(process.argv[2]);
          return 42;
        });
        // Let the Worker report the failed release before the host exits.
        while (!source._hasCleanupFailure) await delay(10);
        console.log(result);
        if (process.argv[3] === "explicit exit") process.exit(7);
        process.exitCode = 7;
      `,
      );
      const child = spawn(process.execPath, [entry, connection.endpoint, mode], {
        cwd: root,
        env: { ...process.env, AW_PROFILE_BOOTSTRAP: bootstrap },
        timeout: 3000,
      });
      const closed = mode === "closed stderr";
      if (closed) child.stderr.destroy();
      const [[status, signal], stdout, stderr] = await Promise.all([
        once(child, "close"),
        text(child.stdout),
        closed ? undefined : text(child.stderr),
      ]);
      assert.equal(signal, null);
      assert.equal(stdout, "42\n");
      assert.equal(status, 7);
      if (!closed) assert.equal(stderr, "AW: source_cleanup_unconfirmed\n");
    },
  );
}

test(
  "background Worker cleanup preserves natural process exit",
  { timeout: 15000 },
  async (t) => {
    const { root, entry, document, connection } = await fixture(t);
    const bootstrap = join(root, "bootstrap.json");
    const preload = new URL("../src/profile-preload.mjs", import.meta.url);
    writeFileSync(
      entry,
      `
      import { Worker } from "node:worker_threads";
      import { createRequire } from "node:module";
      const post = Worker.prototype.postMessage;
      const [stage, mode] = process.argv.slice(2);
      Worker.prototype.postMessage = function (request, ports) {
        if (request.operation !== stage) return post.call(this, request, ports);
        globalThis.held = request.port;
        if (mode === "failed") throw new Error("close failed");
        if (mode === "managed") {
          request.port.postMessage({ error: { code: "source_cleanup_unconfirmed" } });
          request.port.close();
        }
      };
      const { preloadedProfileSource: source } = await import("${preload}");
      const app = createRequire(import.meta.url)("profile-fixture");
      process.exitCode = 7;
      console.log(await app.run(() => 42));
      if (mode === "explicit") {
        await source.teardown(30).catch(e => console.log(e.code));
      }
      process.on("exit", () => {
        if (stage && !globalThis.held) process.exitCode = 8;
      });
    `,
    );
    for (const args of [
      [],
      ["release"],
      ["close"],
      ["close", "explicit"],
      ["close", "failed"],
      ["close", "managed"],
    ]) {
      const [stage, mode] = args;
      const ready = {
        path: join(root, "ready.json"),
        token: "test",
        hooks: [],
      };
      writeFileSync(
        bootstrap,
        JSON.stringify({
          profile: document,
          ...connection,
          cooperative: false,
          // Exercise native fallback with no Service during cooperative startup.
          ...(stage === "release" && {
            endpoint: join(root, "absent.sock"),
            cooperative: true,
            availability: "native_fallback",
          }),
          ...(mode === "managed" && { ready }),
        }),
        { mode: 0o600 },
      );
      const result = spawnSync(process.execPath, [entry, ...args], {
        cwd: root,
        env: {
          ...process.env,
          AW_PROFILE_BOOTSTRAP: args.length ? bootstrap : undefined,
        },
        encoding: "utf8",
        timeout: 3000,
      });
      assert.ifError(result.error);
      assert.equal(
        result.stderr,
        mode === "failed" || mode === "managed"
          ? "AW: source_cleanup_unconfirmed\n"
          : "",
        args.join(" "),
      );
      if (mode === "managed") {
        assert.ok(existsSync(ready.path));
        assert.ok(!existsSync(join(root, "ready.closed")));
      }
      assert.equal(
        result.stdout,
        mode === "explicit" ? "42\nsource_cleanup_unconfirmed\n" : "42\n",
      );
      assert.equal(result.status, 7, args.join(" "));
    }
  },
);
