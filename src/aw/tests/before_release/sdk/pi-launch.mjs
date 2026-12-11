if (!process.env.AW_CONFIG) {
  const sdk = await import("@earendil-works/pi-coding-agent");
  const app = await import("./pi-worker.mjs");
  await app.runWorker({
    createSession: (options) => app.createSession({ sdk, ...options }),
    closeSession: (session) => session.dispose(),
  });
} else {
  const { runPiWorker } = await import("@anolisa/aw-sdk-pi");
  await runPiWorker({
    application: "/opt/pi/fixture/pi-worker.mjs",
    configFile: process.env.AW_CONFIG,
    descriptorFile: process.env.AW_DESCRIPTOR,
    executable: "/usr/bin/aw",
    attachTimeoutMs: 10000,
  });
}
