// Callback failure isolation: an input rejected locally must leave the Task usable,
// while a real connection drop still retires the registration.
import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { chmod, mkdir, mkdtemp, readFile, rename, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { Instance } from "../src/client.mjs";
import { rpc } from "../src/transport.mjs";

const binary =
  process.env.AW_TEST_BINARY ??
  fileURLToPath(new URL("../../../target/debug/aw", import.meta.url));
const contract = JSON.parse(
  await readFile(new URL("../../tests/fixtures/contract.json", import.meta.url)),
);
const payload = () => ({ ...structuredClone(contract.native_before), cwd: process.cwd() });

async function setup() {
  const directory = await mkdtemp(join(tmpdir(), "aw-sdk-cleanup-"));
  const state = join(directory, "state");
  await mkdir(state, { mode: 0o700 });
  const file = join(directory, "config.json");
  await writeFile(file, JSON.stringify({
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
        ["tool.before", "tool.after"].map((name) => [name, { enabled: true, required: false, steps: [] }]),
      ),
    },
  }));
  const endpoint = join(state, "aw.sock");
  let service;
  return {
    endpoint,
    async start() {
      service = spawn(binary, ["service", "serve", "--config", file, "--state-dir", state], { stdio: "ignore" });
      for (let i = 0; i < 100; i++) {
        try {
          await rpc(endpoint, null, { method: "status" }, 1000);
          return;
        } catch (error) {
          if (!error.unavailable) throw error;
        }
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      throw new Error("service readiness deadline");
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
      await rm(directory, { recursive: true, force: true });
    },
  };
}

function makeClient(endpoint, options = {}) {
  return new Instance({
    endpoint,
    target: "app",
    availability: "required",
    timeoutMs: 1500,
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

const bindings = async (endpoint) =>
  (await rpc(endpoint, null, { method: "status" }, 1500)).result.bindings;

test("input the Service rejects fails only its own callback and leaves the Task usable", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint);
  try {
    await server.start();
    await client.connect();
    const first = await client.task();
    const sibling = await client.task();
    const hook = first.routes.hooks[0];
    assert.equal((await first.invoke(hook, payload())).code, 0);
    for (const probe of [1e20, -(2 ** 63), JSON.rawJSON("18446744073709551616"), "caf\udce9.txt"]) {
      await assert.rejects(
        first.invoke(hook, { ...payload(), probe }),
        (error) => error.code === "sdk_input_invalid" && !error.unavailable && !error.requestSent,
      );
    }
    assert.equal(client.state, "ready");
    assert.equal(first.connectionError, undefined);
    assert.equal(sibling.connectionError, undefined);
    assert.equal(first._activeScope(), true);
    for (let i = 0; i < 2; i++) assert.equal((await first.invoke(hook, payload())).code, 0);
    assert.equal((await sibling.invoke(hook, payload())).code, 0);
    await Promise.all([first.close(), sibling.close()]);
    assert.equal(await bindings(server.endpoint), 1);
  } finally {
    await client.closeAttached();
    await server.close();
  }
});

test("a real connection drop on a callback still retires the registration", { timeout: 15000 }, async () => {
  const server = await setup();
  const client = makeClient(server.endpoint);
  // A peer that accepts and closes without replying, standing in at the Service endpoint.
  const stub = net.createServer((socket) => socket.destroy());
  try {
    await server.start();
    await client.connect();
    const first = await client.task();
    await rename(server.endpoint, server.endpoint + ".real");
    try {
      await new Promise((resolve) => stub.listen(server.endpoint, resolve));
      await chmod(server.endpoint, 0o600);
      await assert.rejects(first.invoke(first.routes.hooks[0], payload()), (error) => error.unavailable);
    } finally {
      await new Promise((resolve) => stub.close(resolve));
      await rename(server.endpoint + ".real", server.endpoint);
    }
    assert.equal(client.state, "unavailable");
    assert.equal(first.connectionError?.unavailable, true);
    await assert.rejects(first.call({ method: "status" }), (error) => error.unavailable);
  } finally {
    await client.closeAttached().catch(() => {});
    await server.close();
  }
});
