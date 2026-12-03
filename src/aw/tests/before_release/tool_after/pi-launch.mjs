import { runPiWorker } from "@anolisa/aw-sdk-pi";
await runPiWorker({
  application: "/opt/pi/fixture/pi-worker.mjs",
  configFile: process.env.AW_CONFIG,
  descriptorFile: process.env.AW_DESCRIPTOR,
  executable: "/usr/bin/aw",
  attachTimeoutMs: 10000,
});
