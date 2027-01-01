// Shared real-Service fixture for lifecycle and cleanup tests.
import { configuration, serviceFixture } from "./service-fixture.mjs";
import { contract } from "./rpc-fixture.mjs";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { Instance } from "../src/client.mjs";
import { rpc } from "../src/transport.mjs";

export { contract };
export const payload = () => ({ ...structuredClone(contract.native_before), cwd: process.cwd() });

export async function setup(configure) {
  const directory = await mkdtemp(join(tmpdir(), "aw-sdk-cleanup-"));
  const state = join(directory, "state");
  await mkdir(state, { mode: 0o700 });
  const file = join(directory, "config.json");
  const document = configuration("sdk", {
    "tool.before": { enabled: true, required: false, steps: [] },
    "tool.after": { enabled: true, required: false, steps: [] },
  });
  configure?.(document);
  await writeFile(file, JSON.stringify(document));
  return {
    ...serviceFixture(file, state),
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

export const bindings = async (endpoint, timeoutMs = 1500) =>
  (await rpc(endpoint, null, { method: "status" }, timeoutMs)).result.bindings;
