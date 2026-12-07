import test from "node:test";
import assert from "node:assert/strict";
import {
  mkdtemp,
  mkdir,
  writeFile,
  readFile,
  rm,
  rename,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { once } from "node:events";
import { Admission, AwError, Instance, Task } from "../src/client.mjs";
import { TaskScope } from "../src/task-scope.mjs";
import { rpc } from "../src/transport.mjs";
const binary =
  process.env.AW_TEST_BINARY ??
  fileURLToPath(new URL("../../../target/debug/aw", import.meta.url));
const config = {
  apiVersion: "aw/v1alpha1",
  kind: "AWConfiguration",
  metadata: { name: "sdk" },
  spec: {
    daemon: { startup: "on_demand", endpoint: "auto", state_dir: "auto" },
    execution: { guarantee: "native_hook", default_event_budget_ms: 1000 },
    audit: { enabled: true, payload: "metadata_only" },
    agents: { app: { adapter: "qoder-sdk", argv: ["/bin/true"] } },
    providers: {},
    events: Object.fromEntries(
      ["tool.before", "tool.after"].map((name) => [
        name,
        { enabled: true, required: false, steps: [] },
      ]),
    ),
  },
};
async function setup(configure = () => {}) {
  const directory = await mkdtemp(join(tmpdir(), "aw-sdk-test-"));
  const state = join(directory, "state");
  await mkdir(state, { mode: 0o700 });
  const file = join(directory, "config.json");
  const document = structuredClone(config);
  configure(document);
  await writeFile(file, JSON.stringify(document));
  const endpoint = join(state, "aw.sock");
  let service;
  return {
    endpoint,
    async start() {
      service = spawn(
        binary,
        ["service", "serve", "--config", file, "--state-dir", state],
        { stdio: "ignore" },
      );
      for (let i = 0; i < 100; i++) {
        try {
          await rpc(endpoint, null, { method: "status" }, 1000);
          return;
        } catch (error) {
          if (!error.unavailable) throw error;
        }
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      throw Error("service readiness deadline");
    },
    async stop() {
      if (service && service.exitCode === null) {
        const done = once(service, "exit");
        service.kill("SIGTERM");
        await done;
      }
    },
    async close() {
      await this.stop();
      await rm(directory, { recursive: true });
    },
  };
}
function instance(endpoint, options = {}) {
  return new Instance({
    endpoint,
    target: "app",
    availability: "native_fallback",
    timeoutMs: 300,
    capabilities: {
      adapter: "qoder-sdk",
      version: "public-hooks/v1",
      entrypoint: "sdk-worker",
      events: { "tool.before": ["observe"], "tool.after": ["observe"] },
    },
    install: async () => true,
    ...options,
  });
}
const contract = JSON.parse(
  await readFile(
    new URL("../../tests/fixtures/contract.json", import.meta.url),
  ),
);
const payload = () => ({
  ...structuredClone(contract.native_before),
  cwd: process.cwd(),
});

test(
  "absence, transport loss and recovery affect only new tasks",
  { timeout: 15000 },
  async () => {
    const server = await setup();
    const client = instance(server.endpoint);
    try {
      assert.equal(await client.connect(), false);
      const absent = await client.task();
      assert.equal(absent.fallback, true);
      await server.start();
      assert.equal(await client.connect(), true);
      const active = await client.task();
      const hook = active.routes.hooks[0];
      assert.equal((await active.invoke(hook, payload())).code, 0);
      await server.stop();
      assert.equal((await active.invoke(hook, payload())).code, 0);
      assert.equal(active.fallback, true);
      const start = performance.now();
      for (let i = 0; i < 10; i++) await active.invoke(hook, payload());
      assert.ok(
        performance.now() - start < 100,
        "fallback does not perform RPC",
      );
      await server.start();
      assert.equal(await client.connect(), true);
      assert.equal(active.fallback, true);
      assert.equal(absent.fallback, true);
      const fresh = await client.task();
      assert.equal(fresh.fallback, false);
      await fresh.close();
    } finally {
      await client.close();
      await server.close();
    }
  },
);
test(
  "explicit configuration errors and cancellation never become fallback",
  { timeout: 15000 },
  async () => {
    const server = await setup();
    const client = instance(server.endpoint, { target: "missing" });
    try {
      await server.start();
      await assert.rejects(client.connect(), (error) => !error.unavailable);
      await assert.rejects(client.task());
      const ok = instance(server.endpoint);
      await ok.connect();
      const abort = new AbortController();
      abort.abort();
      await assert.rejects(ok.task({ signal: abort.signal }));
      await ok.close();
    } finally {
      await client.close();
      await server.close();
    }
  },
);

async function until(check) {
  const expires = performance.now() + 5000;
  while (!check()) {
    assert.ok(performance.now() < expires, "reconnect deadline");
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
}

test(
  "fallback detach releases retained tasks",
  { timeout: 15000 },
  async () => {
    const server = await setup();
    const client = instance(server.endpoint);
    let moved = false;
    try {
      await server.start();
      await client.connect();
      const task = await client.task();
      await rename(server.endpoint, `${server.endpoint}.held`);
      moved = true;
      assert.equal(
        (await task.invoke(task.routes.hooks[0], payload())).code,
        0,
      );
      await rename(`${server.endpoint}.held`, server.endpoint);
      moved = false;
      assert(task.fallback);
      await client.detachControl();
      await task.close();
      assert(task.closed);
      assert(!client.tasks.has(task));
      await client.close();
      assert.equal(
        (await rpc(server.endpoint, null, { method: "status" }, 500)).result
          .bindings,
        0,
      );
    } finally {
      if (moved) await rename(`${server.endpoint}.held`, server.endpoint);
      try {
        await client.close();
      } finally {
        await server.close();
      }
    }
  },
);

test(
  "required background recovery retires the generation without fallback",
  { timeout: 15000 },
  async () => {
    const server = await setup();
    const client = instance(server.endpoint, {
      availability: "required",
      reconnectMs: 100,
    });
    try {
      client.start();
      await until(() => client.lastError?.unavailable);
      await server.start();
      await until(() => client.state === "ready");
      const active = await client.task();
      const sibling = await client.task();
      const original = client.connection.identity.generation;
      await server.stop();
      await assert.rejects(
        active.invoke(active.routes.hooks[0], payload()),
        (e) => e.unavailable,
      );
      assert.equal(client.state, "unavailable");
      assert.equal(active.fallback, false);
      assert.equal(sibling.fallback, false);
      await assert.rejects(client.task(), /instance_not_ready/);
      await new Promise((resolve) => setTimeout(resolve, 250));
      assert.ok(
        client.timer,
        "transport failures keep background recovery running",
      );
      await server.start();
      await until(() => client.state === "ready");
      assert.notEqual(client.connection.identity.generation, original);
      for (const task of [active, sibling]) {
        await assert.rejects(
          task.invoke(task.routes.hooks[0], payload()),
          (e) => e.unavailable,
        );
        assert.equal(task.fallback, false);
        await task.close();
      }
      const fresh = await client.task();
      assert.equal(
        (await fresh.invoke(fresh.routes.hooks[0], payload())).code,
        0,
      );
      await fresh.close();
    } finally {
      await client.close();
      await server.close();
    }
  },
);

test(
  "required recovery on the same Service drains the retired registration",
  { timeout: 15000 },
  async () => {
    const server = await setup();
    const client = instance(server.endpoint, { availability: "required" });
    let moved = false;
    try {
      await server.start();
      await client.connect();
      const task = await client.task();
      const original = client.connection;
      await rename(server.endpoint, `${server.endpoint}.held`);
      moved = true;
      await assert.rejects(task.invoke(task.routes.hooks[0], payload()), {
        code: "ENOENT",
      });
      await rename(`${server.endpoint}.held`, server.endpoint);
      moved = false;
      await client.connect();
      assert.equal(
        client.connection.identity.generation,
        original.identity.generation,
      );
      assert.notEqual(
        client.connection.handle.binding.instance_id,
        original.handle.binding.instance_id,
      );
      await task.close();
      const fresh = await client.task();
      assert.equal(
        (await fresh.invoke(fresh.routes.hooks[0], payload())).code,
        0,
      );
      await fresh.close();
    } finally {
      if (moved) await rename(`${server.endpoint}.held`, server.endpoint);
      await client.close();
      await server.close();
    }
  },
);

test(
  "shared Admission waits at input and shares one Task through cancellation",
  { timeout: 15000 },
  async () => {
    const server = await setup((document) => {
      document.spec.agents.app.adapter = "sdk";
      document.spec.events["input.submit"] = {
        enabled: true,
        required: false,
        steps: [],
      };
    });
    const client = instance(server.endpoint, {
      capabilities: {
        adapter: "sdk",
        version: "aw-hook-source/v1",
        entrypoint: "application",
        events: Object.fromEntries(
          ["input.submit", "tool.before", "tool.after"].map((event) => [
            event,
            ["observe"],
          ]),
        ),
      },
    });
    const admission = new Admission(client, {
      events: ["input.submit", "tool.before", "tool.after"],
    });
    let settled = false;
    const first = admission.prepare().finally(() => (settled = true));
    const second = admission.prepare();
    try {
      assert.equal(first instanceof Promise, true);
      await new Promise((resolve) => setTimeout(resolve, 30));
      assert.equal(settled, false);
      assert.equal(client.tasks.size, 0);
      await server.start();
      await client.connect();
      await Promise.all([first, second]);
      assert.equal(client.tasks.size, 1);
      assert.equal(admission.fallback, false);
      assert.deepEqual(
        await admission.emit("input.submit", {
          session_id: "session",
          turn_id: "turn",
          text: "hello",
        }),
        { decision: "continue", coverage: "not_configured" },
      );
      await Promise.all([admission.close(), admission.close()]);
      assert.equal(client.tasks.size, 0);
      assert.throws(
        () => admission.prepare(),
        (error) => error.name === "AbortError",
      );
    } finally {
      await admission.close();
      await Promise.allSettled([first, second]);
      await client.close();
      await server.close();
    }
  },
);

test(
  "shared Admission preserves deadlines, explicit errors and tool fallback",
  { timeout: 5000 },
  async () => {
    const client = instance("/tmp/aw-sdk-missing.sock");
    const tool = new Admission(client, { events: ["tool.before"] });
    const required = instance("/tmp/aw-sdk-missing.sock", {
      availability: "required",
    });
    const gate = new Admission(required, {
      events: ["tool.after"],
      timeoutMs: 100,
    });
    try {
      await tool.prepare();
      assert.equal(tool.fallback, true);
      await assert.rejects(
        gate.prepare(),
        (error) => error.name === "AbortError",
      );
      assert.equal(gate.task, undefined);
      client.lastError = new Error("policy_invalid");
      const failed = new Admission(client, { events: ["tool.before"] });
      await assert.rejects(failed.prepare(), /policy_invalid/);
      await failed.close();
      const cancelled = new Admission(required, { events: ["tool.after"] });
      const waiting = cancelled.prepare();
      const rejected = assert.rejects(
        waiting,
        (error) => error.name === "AbortError",
      );
      await cancelled.close();
      await rejected;
      assert.equal(required.tasks.size, 0);
    } finally {
      await Promise.all([tool.close(), gate.close()]);
      await Promise.all([client.close(), required.close()]);
    }
  },
);

test(
  "fallback close joins detach before root removal",
  { timeout: 15000 },
  async () => {
    const server = await setup();
    const client = instance(server.endpoint);
    try {
      await server.start();
      await client.connect();
      const task = await client.task();
      client.lost(task.connection);
      let released = false;
      let concurrentClose;
      Object.defineProperty(task.connection, "released", {
        get() {
          return released;
        },
        set(value) {
          // The root is removed remotely, before its local completion flag is set.
          concurrentClose = task.close();
          void concurrentClose.catch(() => {});
          released = value;
        },
      });
      await client.detachControl();
      await concurrentClose;
      assert(task.closed);
      assert(!client.tasks.has(task));
      assert.equal(
        (await rpc(server.endpoint, null, { method: "status" }, 500)).result
          .bindings,
        0,
      );
    } finally {
      await client.close();
      await server.close();
    }
  },
);

test(
  "deferred Scope acknowledgement permits wiring before execution and releases failed wiring",
  { timeout: 15000 },
  async () => {
    const server = await setup();
    const client = instance(server.endpoint, { availability: "required" });
    try {
      await server.start();
      await client.connect();
      const uninstalled = await client.task({ deferAcknowledgement: true });
      assert.equal(uninstalled.routes.hooks[0].event, "tool.before");
      await assert.rejects(
        uninstalled.invokeStep(uninstalled.routes.hooks[0], payload()),
        (error) => error.code === "scope_unacknowledged",
      );
      await uninstalled.close();

      const task = await client.task({ deferAcknowledgement: true });
      await task.acknowledge();
      assert.equal((await task.invoke(task.routes.hooks[0], payload())).code, 0);
      await client.close();
      assert.equal(
        (await rpc(server.endpoint, null, { method: "status" }, 500)).result.bindings,
        0,
      );
    } finally {
      await client.close();
      await server.close();
    }
  },
);

test(
  "SDK TaskScope carries the shared resident Scope protocol over one Task",
  { timeout: 15000 },
  async () => {
    const server = await setup();
    const client = instance(server.endpoint, { availability: "required" });
    try {
      await server.start();
      await client.connect();
      const scope = new TaskScope(client, { timeoutMs: 2000 });
      await scope.open(process.cwd(), {});
      const routes = await scope.policy();
      const hook = routes.hooks.find((route) => route.event === "tool.before");
      // Native wiring installs from the snapshot before the Scope is acknowledged.
      await assert.rejects(
        scope.task.invokeStep(hook, payload()),
        (error) => error.code === "scope_unacknowledged",
      );
      await scope.acknowledge();
      assert.ok(scope.invocationLimit > 0);
      scope.begin();
      const { tool_use_id, tool_name, tool_input } = payload();
      await scope.register(tool_use_id, tool_name, tool_input);
      assert.equal((await scope.invoke(hook, payload())).code, 0);
      await scope.drain();
      await assert.rejects(
        scope.command("ready", {}),
        (error) => error.code === "unsupported_scope_operation",
      );
      await scope.close();
      assert.equal(
        (await rpc(server.endpoint, null, { method: "status" }, 500)).result.bindings,
        1,
      );
      await client.close();
      assert.equal(
        (await rpc(server.endpoint, null, { method: "status" }, 500)).result.bindings,
        0,
      );
    } finally {
      await client.close();
      await server.close();
    }
  },
);

test("attached release retires an uncertain registration and recovers on the same Service", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = instance(server.endpoint, { availability: "required", reconnectMs: 100 });
  const admit = () => new Admission(client, { events: ["tool.before"], timeoutMs: 1500 });
  try {
    await server.start();
    client.listen({ automatic: true });
    const first = admit();
    assert.ok(await first.prepareAttached());
    assert.equal(first.attached, true);
    await rename(server.endpoint, server.endpoint + ".offline");
    try {
      await first.closeAttached();
      assert.equal(first.attached, false);
      assert.notEqual(client.state, "ready");
    } finally {
      await rename(server.endpoint + ".offline", server.endpoint);
    }
    await until(() => client.state === "ready");
    assert.equal(client.tasks.has(first.task), false);
    const next = admit();
    assert.ok(await next.prepareAttached());
    assert.equal(next.attached, true);
    assert.notEqual(next.task.connection, first.task.connection);
    await next.closeAttached();
  } finally {
    await client.close();
    await server.close();
  }
});

test("only the admitted Task keeps its selectors after attachment loss", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = instance(server.endpoint);
  const admit = () => new Admission(client, { events: ["tool.before"] });
  try {
    await server.start();
    await client.connect();
    const first = admit();
    const snapshot = await first.prepareAttached();
    assert.ok(snapshot);
    const sibling = admit();
    assert.ok(await sibling.prepareAttached());
    first.task.call = async () => undefined;
    first.task.closeEvent = async () => { throw Error("fixture cleanup failure"); };
    await assert.rejects(first.invoke(snapshot.hooks[0], payload()), { code: "invalid_callback_response" });
    assert.equal(first.attached, false);
    assert.equal(sibling.attached, true);
    assert.equal(await first.prepareAttached(), snapshot);
    await server.stop();
    await sibling.invoke(snapshot.hooks[0], payload());
    assert.equal(sibling.attached, false);
    assert.equal(await sibling.prepareAttached(), sibling.routes);
    const next = admit();
    assert.equal(await next.prepareAttached(), undefined);
    next.cancel();
    await assert.rejects(next.prepareAttached(), { name: "AbortError" });
    await Promise.all([first, sibling, next].map(a => a.closeAttached()));
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("an already reclaimed child does not interrupt its sibling", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = instance(server.endpoint, { availability: "required" });
  try {
    await server.start();
    await client.connect();
    const first = await client.task();
    const sibling = await client.task();
    await rpc(server.endpoint, first.connection.identity, {
      method: "release_instance", instance_id: first.binding.instance_id,
    }, 1000);
    await assert.rejects(first.close());
    assert.equal(client.state, "ready");
    assert.equal((await sibling.invoke(sibling.routes.hooks[0], payload())).code, 0);
    await sibling.close();
    assert.equal(client.state, "unavailable");
    assert.equal(await client.connect(), true);
  } finally {
    await client.close();
    await server.close();
  }
});

const bindings = async (endpoint) =>
  (await rpc(endpoint, null, { method: "status" }, 500)).result.bindings;

test("a failed controller withdrawal still drains child Tasks and the root registration", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = instance(server.endpoint, { availability: "required", reconnectMs: 100 });
  try {
    await server.start();
    client.listen({ automatic: true });
    await until(() => client.state === "ready" && client.controlKey);
    const task = await client.task();
    assert.equal(await bindings(server.endpoint), 2);
    const failure = new AwError("sdk_control_withdraw_failed");
    const call = client.controller.call.bind(client.controller);
    client.controller.call = (command) =>
      command.action === "withdraw" ? Promise.reject(failure) : call(command);
    await assert.rejects(client.close(), (error) => error === failure);
    assert.equal(client.controller.finished, true);
    assert.equal(task.closed, true);
    assert.equal(client.state, "closed");
    assert.equal(client.connection, undefined);
    assert.equal(await bindings(server.endpoint), 0);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("an offline root release keeps its handle; concurrent retries share one release", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = instance(server.endpoint, { availability: "required" });
  try {
    await server.start();
    await client.connect();
    const connection = client.connection;
    await rename(server.endpoint, server.endpoint + ".offline");
    try {
      await client.close();
    } finally {
      await rename(server.endpoint + ".offline", server.endpoint);
    }
    assert.equal(client.state, "closed");
    assert.equal(client.connection, connection);
    assert.equal(connection.released, undefined);
    assert.equal(await bindings(server.endpoint), 1);
    const release = client.releaseRegistration.bind(client);
    let releases = 0;
    client.releaseRegistration = (value) => (releases++, release(value));
    await Promise.all([client.close(), client.close()]);
    assert.equal(releases, 1);
    assert.equal(connection.released, true);
    assert.equal(client.connection, undefined);
    assert.equal(await bindings(server.endpoint), 0);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("a Task acknowledged while the Instance closes is never returned", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = instance(server.endpoint, { availability: "required" });
  const acknowledge = Task.prototype.acknowledge;
  try {
    await server.start();
    await client.connect();
    const acknowledged = Promise.withResolvers();
    const resume = Promise.withResolvers();
    Task.prototype.acknowledge = async function () {
      await acknowledge.call(this);
      acknowledged.resolve(this);
      await resume.promise;
    };
    const opening = client.task();
    const task = await acknowledged.promise;
    assert.equal(task.acknowledged, true);
    const closing = client.close();
    resume.resolve();
    await assert.rejects(opening, { code: "instance_closed" });
    await closing;
    assert.equal(task.closed, true);
    assert.equal(await bindings(server.endpoint), 0);
  } finally {
    Task.prototype.acknowledge = acknowledge;
    await client.closeAttached();
    await server.close();
  }
});

test("an uncertain child release leaves healthy sibling Tasks running", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = instance(server.endpoint, { availability: "required" });
  try {
    await server.start();
    await client.connect();
    const first = await client.task();
    const sibling = await client.task();
    await rename(server.endpoint, server.endpoint + ".offline");
    try {
      await assert.rejects(first.close(), (error) => error.unavailable);
    } finally {
      await rename(server.endpoint + ".offline", server.endpoint);
    }
    assert.equal(client.state, "ready");
    assert.equal(sibling.connectionError, undefined);
    assert.equal((await sibling.invoke(sibling.routes.hooks[0], payload())).code, 0);
    // The uncertain registration retires only after its last sibling drains.
    await sibling.close();
    assert.equal(client.state, "unavailable");
    await client.close();
    assert.equal(await bindings(server.endpoint), 0);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});
