// Shared real-Service fixture for the cleanup suites.
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { Instance } from "../src/client.mjs";
import { rpc } from "../src/transport.mjs";

const binary =
  process.env.AW_TEST_BINARY ??
  fileURLToPath(new URL("../../../target/debug/aw", import.meta.url));
export const contract = JSON.parse(
  await readFile(new URL("../../tests/fixtures/contract.json", import.meta.url)),
);
export const payload = () => ({ ...structuredClone(contract.native_before), cwd: process.cwd() });

export async function setup() {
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

export function makeClient(endpoint, options = {}) {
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

export const bindings = async (endpoint) =>
  (await rpc(endpoint, null, { method: "status" }, 1500)).result.bindings;
