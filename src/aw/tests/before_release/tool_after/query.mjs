import { startDaemon, startup } from "@qoder-ai/qoder-agent-sdk";
import { listen } from "./warm-wiring.mjs";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { readFileSync, writeFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
const token = readFileSync(0, "utf8").trim();
if (!token) throw Error("Qoder test login required");
let daemon, wiring, admission, warm, session;
try {
  daemon = await startDaemon({
    env: { ...process.env, QODER_PERSONAL_ACCESS_TOKEN: token },
    auth: {
      type: "accessToken",
      accessToken: { envVar: "QODER_PERSONAL_ACCESS_TOKEN" },
    },
    stderr: () => {},
  });
  wiring = await listen(process.env.AW_CONFIG, process.env.AW_DESCRIPTOR);
  const prepared = wiring.prepare({
    daemon,
    cwd: process.cwd(),
    sessionId: randomUUID(),
    persistSession: false,
    settingSources: [],
    permissionMode: "bypassPermissions",
    tools: ["Bash"],
    model: "auto",
    maxTurns: 3,
  });
  admission = prepared.admission;
  warm = await startup({ options: prepared.integration.options });
  await promisify(execFile)("/usr/bin/aw", [
    "connect",
    "--config",
    process.env.AW_CONFIG,
    "--sdk-pid",
    String(process.pid),
    "--timeout-ms",
    "15000",
  ]);
  session = prepared.integration.bind(
    warm.query(
      "Use Bash exactly once to execute cat fixture.txt. Reply with the exact entire output verbatim. Do not retry or use other tools.",
    ),
  );
  const delivered = [],
    reply = [];
  let complete = false;
  for await (const m of session) {
    if (m.type === "result") complete = !m.is_error;
    if (m.type === "user" || m.type === "assistant") {
      for (const b of m.message.content) {
        if (m.type === "user" && b.type === "tool_result")
          delivered.push(b.content);
        if (m.type === "assistant" && b.type === "text") reply.push(b.text);
      }
    }
  }
  const result = JSON.stringify({ delivered, reply, complete });
  if (result.includes(token)) throw Error("unexpected response");
  writeFileSync("/evidence/query.json", result);
  if (!complete || prepared.integration.failure) throw Error("incomplete turn");
} catch (e) {
  console.error(String(e).replaceAll(token, "[removed]").slice(0, 240));
  process.exitCode = 1;
} finally {
  admission?.cancel();
  await session?.close();
  await warm?.close();
  await admission?.close();
  await wiring?.instance.close();
  await daemon?.stop();
}
