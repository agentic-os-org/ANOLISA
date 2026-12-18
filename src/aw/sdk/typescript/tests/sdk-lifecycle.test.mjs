import assert from "node:assert/strict";
import { once } from "node:events";
import { rename } from "node:fs/promises";
import { createRequire } from "node:module";
import test from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { Worker } from "node:worker_threads";
import {
  packProfileError,
  unpackProfileError,
} from "../src/profile-connection.mjs";
import { ProfileSource } from "../src/profile-source.mjs";
import { SourceDenied } from "../src/sources.mjs";
import { bindings, makeClient, setup } from "./cleanup-fixture.mjs";
import {
  appFixture,
  policyFixture,
  profile,
  target,
} from "./profile-fixture.mjs";

test(
  "teardown terminates an unresponsive worker and closes its reply port",
  { timeout: 5000 },
  async (t) => {
    const { root, entry } = appFixture(t, {
      "main.cjs": "exports.f = () => 1;",
    });
    const service = await policyFixture(t, root, []);
    const source = await ProfileSource.probe(profile([target("f")]), {
      resolveFrom: entry,
    });
    await source.install().verify();
    await source.activate({ endpoint: service.endpoint, target: "fixture" });
    // Shorten only the internal deadline so a missing reply fails quickly.
    const schedule = globalThis.setTimeout;
    t.mock.method(globalThis, "setTimeout", (fn, ms, ...args) =>
      schedule(fn, ms === 60_000 ? 200 : ms, ...args),
    );
    let exited, disconnected;
    t.mock.method(
      Worker.prototype,
      "postMessage",
      function ({ operation, port }) {
        assert.equal(operation, "close");
        exited = once(this, "exit");
        disconnected = once(port, "close");
        t.after(() => port.close());
      },
    );
    await assert.rejects(source.teardown(100), {
      code: "source_cleanup_unconfirmed",
    });
    assert.equal(source.state, "draining");
    await Promise.all([exited, disconnected]);
    assert.equal(source.state, "closed");
  },
);

test(
  "a longer teardown wait can confirm the same slow worker close",
  { timeout: 5000 },
  async (t) => {
    const { root, entry } = appFixture(t, {
      "main.cjs": "exports.f = () => 1;",
    });
    const service = await policyFixture(t, root, []);
    const source = await ProfileSource.probe(profile([target("f")]), {
      resolveFrom: entry,
    });
    await source.install().verify();
    await source.activate({ endpoint: service.endpoint, target: "fixture" });
    const post = Worker.prototype.postMessage;
    const close = t.mock.method(
      Worker.prototype,
      "postMessage",
      function (...args) {
        assert.equal(args[0].operation, "close");
        setTimeout(() => post.apply(this, args), 250);
      },
    );
    await assert.rejects(source.teardown(100), {
      code: "source_cleanup_unconfirmed",
    });
    await source.teardown(1000);
    assert.equal(close.mock.callCount(), 1);
    assert.equal(source.state, "closed");
    assert.deepEqual(service.released(), ["task"]);
  },
);

test(
  "a sync timeout after admission releases the session before teardown",
  { timeout: 10000 },
  async (t) => {
    const { root, entry } = appFixture(t, {
      "main.cjs": "exports.f = () => 1;",
    });
    const service = await policyFixture(t, root, []);
    const source = await ProfileSource.probe(profile([target("f")]), {
      resolveFrom: entry,
    });
    await source.install().verify();
    try {
      await source.activate({
        endpoint: service.endpoint,
        target: "fixture",
        cooperative: true,
      });
      const app = createRequire(entry)("profile-fixture");
      // Force the timeout branch after the worker has posted its acquire reply.
      const wait = Atomics.wait;
      t.mock.method(
        Atomics,
        "wait",
        (...args) => {
          assert.notEqual(wait(...args), "timed-out");
          return "timed-out";
        },
        { times: 1 },
      );
      assert.throws(() => app.f(), { code: "source_unavailable" });
      for (let i = 0; i < 100 && !service.released().length; i++)
        await delay(10);
      assert.deepEqual(service.released(), ["task"]);
      assert.equal(app.f(), 1);
    } finally {
      await source.teardown();
    }
  },
);

test("profile denial preserves the tool execution flag across the worker boundary", () => {
  for (const flag of [true, false, undefined]) {
    const denial = new SourceDenied("tool.after", {
      callId: "call",
      toolExecuted: flag,
    });
    const copy = unpackProfileError(structuredClone(packProfileError(denial)));
    assert(copy instanceof SourceDenied);
    assert.equal(copy.callId, "call");
    assert.equal(copy.toolExecuted, flag);
  }
});

test("stop waits for the current release and leaves the rest for close", async () => {
  const instance = makeClient("/unused");
  const gate = Promise.withResolvers();
  const first = {
    async close() {
      await gate.promise;
      instance.releases.delete(first);
    },
  };
  const second = {
    async close() {
      instance.releases.delete(second);
    },
  };
  instance.releases.add(first).add(second);
  const retry = instance.retryRelease();
  let stopped = false;
  const stopping = instance.stop().then(() => {
    stopped = true;
  });
  await delay(0);
  assert.equal(stopped, false);
  gate.resolve();
  await Promise.all([retry, stopping]);
  assert.deepEqual([...instance.releases], [second]);
  assert.equal(instance.releaseTimer, undefined);
  await instance.close();
  assert.equal(instance.releases.size, 0);
});

test(
  "a new failed release stays paused until close",
  { timeout: 10000 },
  async () => {
    const server = await setup();
    const client = makeClient(server.endpoint);
    try {
      await server.start();
      await client.connect();
      await client.stop();
      const task = await client.task();
      await rename(server.endpoint, server.endpoint + ".offline");
      try {
        await assert.rejects(task.close(), { code: "ENOENT" });
      } finally {
        await rename(server.endpoint + ".offline", server.endpoint);
      }
      assert(client.releases.has(task));
      assert.equal(client.releasePaused, true);
      assert.equal(client.releaseTimer, undefined);
      await client.close();
      assert.equal(await bindings(server.endpoint), 0);
    } finally {
      await client.closeAttached();
      await server.close();
    }
  },
);
