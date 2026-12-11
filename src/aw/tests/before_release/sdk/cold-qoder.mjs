import { startDaemon, startup } from "@qoder-ai/qoder-agent-sdk";
import { createInterface } from "node:readline";

// The parent sends login and admission signals over a private pipe.
const lines = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const token = JSON.parse((await lines.next()).value).token;
let daemon, wiring, entry, warm;
try {
  daemon = await startDaemon({
    env: { ...process.env, QODER_PERSONAL_ACCESS_TOKEN: token },
    auth: {
      type: "accessToken",
      accessToken: { envVar: "QODER_PERSONAL_ACCESS_TOKEN" },
    },
    stderr: () => {},
  });
  const options = {
    daemon,
    cwd: process.cwd(),
    persistSession: false,
    settingSources: [],
    tools: [],
    model: "auto",
    maxTurns: 1,
  };
  if (process.env.AW_CONFIG) {
    const { listen } = await import("./warm-wiring.mjs");
    wiring = await listen(process.env.AW_CONFIG, process.env.AW_DESCRIPTOR);
    entry = wiring.prepare(options);
  }
  warm = await startup({ options: entry?.integration.options ?? options });
  console.log(JSON.stringify({ ready: true }));
  if ((await lines.next()).done) throw Error("Missing admission signal");
  if (entry) {
    await entry.admission.prepare();
    if (entry.admission.fallback) throw Error("AW admission fell back");
  }
  console.log(JSON.stringify({ session: true }));
} catch {
  process.exitCode = 1;
} finally {
  await warm?.close();
  await entry?.admission.close();
  await wiring?.instance.close();
  await daemon?.stop();
}
