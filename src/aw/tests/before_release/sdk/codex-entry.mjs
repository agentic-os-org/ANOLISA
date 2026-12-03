import { startCodexWorker } from "@anolisa/aw-sdk/codex-worker";
const worker = await startCodexWorker({
  awExecutable: "/usr/bin/aw",
  executable: "/opt/bridge/node_modules/.bin/codex",
  configFile: process.env.AW_CONFIG,
  descriptorFile: process.env.AW_DESCRIPTOR,
  port: Number(process.env.MODEL_PORT || 9),
  attachTimeoutMs: 5000,
  modelCatalogFile: process.env.CODEX_HOME + "/models.json",
  gateway: {
    provider: "gateway",
    name: "Fixture",
    envKey: "LOCAL_CODEX_GATEWAY_KEY",
  },
});
process.once("SIGTERM", () => void worker.close());
await worker.done;
