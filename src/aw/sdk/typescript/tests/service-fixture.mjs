/** Shared configuration and restartable local Service for SDK integration tests. */
import { execFile, spawn } from "node:child_process";
import { once } from "node:events";
import { writeFile } from "node:fs/promises";
import { promisify } from "node:util";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { rpc } from "../src/transport.mjs";

export const binary = process.env.AW_TEST_BINARY ??
  fileURLToPath(new URL("../../../target/debug/aw", import.meta.url));

const execute = promisify(execFile);

export async function writeDescriptor({ configFile, descriptorFile }, profile, agent = "app") {
  const { stdout } = await execute(binary, [
    "config", "descriptor", "--config", configFile, "--agent", agent, "--profile", profile,
  ], { timeout: 10000 });
  await writeFile(descriptorFile, stdout, { mode: 0o600 });
  return descriptorFile;
}

export function configuration(name, events, {
  state, providers = {}, budget = 1000, adapter = "qoder-sdk", sdk,
} = {}) {
  return {
    apiVersion: "aw/v1alpha1",
    kind: "AWConfiguration",
    metadata: { name },
    spec: {
      daemon: { startup: state ? "external" : "on_demand", endpoint: "auto", state_dir: state ?? "auto" },
      execution: { guarantee: "native_hook", default_event_budget_ms: budget },
      audit: { enabled: true, payload: "metadata_only" },
      agents: { app: { adapter, argv: ["/bin/true"], sdk } },
      providers,
      events,
    },
  };
}

export function serviceFixture(file, state) {
  const endpoint = join(state, "aw.sock");
  let child;
  async function stop() {
    const service = child;
    if (!service || service.exitCode !== null || service.signalCode !== null) return;
    const stopped = once(service, "exit");
    service.kill("SIGTERM");
    const timer = setTimeout(() => service.kill("SIGKILL"), 3000);
    try {
      await stopped;
    } finally {
      clearTimeout(timer);
    }
  }
  async function start() {
    child = spawn(binary, ["service", "serve", "--config", file, "--state-dir", state], {
      stdio: "ignore",
    });
    await once(child, "spawn");
    try {
      const deadline = Date.now() + 10000;
      while (child.exitCode === null && child.signalCode === null && Date.now() < deadline) {
        try {
          await rpc(endpoint, null, { method: "status" }, 1000);
          return;
        } catch (error) {
          if (!error.unavailable) throw error;
        }
        await delay(10);
      }
      throw new Error("aw service failed to start");
    } catch (error) {
      await stop();
      throw error;
    }
  }
  return { endpoint, start, stop };
}
