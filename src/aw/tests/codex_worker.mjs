/** Dedicated application process for the pinned cooperative stdio acceptance. */
import { startCodexWorker } from "../sdk/typescript/src/codex-worker.mjs";

const [awExecutable, executable, configFile, descriptorFile, port] = process.argv.slice(2);
const worker = await startCodexWorker({
  awExecutable, executable, configFile, descriptorFile, port: Number(port), attachTimeoutMs: 2000,
  modelCatalogFile: process.env.CODEX_HOME + "/models.json",
  gateway: { provider: "gateway", name: "Fixture", envKey: "LOCAL_CODEX_GATEWAY_KEY" },
});
process.once("SIGTERM", () => { void worker.close(); });
await worker.done;
