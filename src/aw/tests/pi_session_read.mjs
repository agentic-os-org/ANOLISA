/** Real Pi SDK / AW / sec-core acceptance. See the TypeScript SDK README. */
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const { AW_TEST_BINARY: aw, AW_SEC_CORE_PROVIDER: provider,
  AGENT_SEC_DAEMON_SOCKET: socket, PI_SDK_ENTRY: piEntry } = process.env;
const mode = process.argv[2] ?? "--combined";
assert(["--combined", "--audit-only", "--session-only", "--scan-only"].includes(mode));
const restrictSession = mode === "--combined" || mode === "--session-only";
const scan = mode === "--combined" || mode === "--scan-only";
assert(aw && piEntry && (!scan || (provider && socket)), "missing Pi/AW acceptance prerequisites");
const { createReadToolDefinition } = await import(piEntry);
const root = fs.mkdtempSync(join(tmpdir(), "aw-pi-read-"));
const text = "shared Pi document";
const file = join(root, "document.txt");
const marker = "Authorization: Bearer sk-live-" + "0123456789abcdef".repeat(2);
const sensitive = join(root, marker);
const entry = join(root, "app.mjs");
const pkg = join(root, "node_modules", "app-tools");
const deployment = join(root, ".aw-session-tool");
const state = join(deployment, "state");
const policyFile = join(deployment, "aw.yaml");
const prepare = fileURLToPath(new URL("../sdk/typescript/examples/session-tool/prepare.mjs", import.meta.url));
let service, exited;
try {
  fs.mkdirSync(pkg, { recursive: true });
  fs.mkdirSync(join(root, "node_modules", "@anolisa"));
  fs.symlinkSync(fileURLToPath(new URL("../sdk/typescript/", import.meta.url)), join(root, "node_modules/@anolisa/aw-sdk"));

  fs.writeFileSync(file, text);
  fs.writeFileSync(sensitive, text);
  fs.writeFileSync(join(pkg, "package.json"), JSON.stringify({
    name: "app-tools", version: "1.0.0", exports: "./index.cjs",
  }));
  fs.writeFileSync(join(pkg, "index.cjs"), `
    exports.entered = [];
    exports.readArtifact = async function readArtifact(input, session, callId) {
      exports.entered.push(session);
      return exports.tool.execute(callId, input);
    };
  `);
  const app = createRequire(entry)("app-tools");
  app.tool = createReadToolDefinition(root);
  assert.equal((await app.readArtifact({ path: file }, "B", randomUUID())).content[0].text, text);

  const consumers = [];
  if (restrictSession) consumers.push("--allow-session", "A");
  if (scan) consumers.push("--sec-core", provider, "--socket", socket);
  execFileSync(process.execPath, [prepare, "app-tools#readArtifact", "arg.1", ...consumers], {
    cwd: root, env: { ...process.env, AW_BINARY: aw }, timeout: 15000,
  });
  service = spawn(aw, ["service", "serve", "--config", policyFile, "--state-dir", state],
    { stdio: ["ignore", "ignore", "inherit"] });
  let startupError;
  service.once("error", error => { startupError = error; });
  exited = new Promise(resolve => service.once("close", resolve));
  const deadline = Date.now() + 5000;
  while (!fs.existsSync(join(state, "aw.sock"))) {
    if (startupError) throw startupError;
    assert(service.exitCode === null && Date.now() < deadline, "AW Service failed to start");
    await delay(10);
  }
  fs.copyFileSync(new URL("fixtures/pi-session-read/app.mjs", import.meta.url), entry);
  const { readA, readB, scanControl, entered } = JSON.parse(execFileSync(process.execPath,
    ["--import", "@anolisa/aw-sdk/profile-preload", entry, mode, sensitive], {
      cwd: root, encoding: "utf8", timeout: 15000,
      env: { ...process.env, AW_PROFILE_BOOTSTRAP: join(deployment, "bootstrap.json") },
    }));
  const records = fs.readdirSync(state, { recursive: true }).filter(f => f.endsWith(".jsonl"))
    .flatMap(f => fs.readFileSync(join(state, f), "utf8").split("\n").filter(Boolean))
    .map(line => JSON.parse(line).record);
  const facts = records.map(r => r.plan?.executionEvent?.data).filter(f => f?.name === "tool.before");
  const calls = records.filter(r => r.phase === "completed" && r.kind === "provider");
  if (!scan && !restrictSession) assert.equal(calls.length, 0);
  assert.equal(facts.length, scan ? 3 : 2);
  const outcomes = facts.map(({ subject }) => {
    const call = subject.toolCallId;
    const plan = records.find(r => r.plan?.event?.tool?.call_id === call)?.plan;
    const steps = plan ? calls.filter(r => r.call.host_event_id === plan.host_event_id) : [];
    for (const step of steps) assert.equal(step.status, "ok");
    return { session: subject.sessionId, call, steps: steps.map(s => [s.call.step_id, s.policy_block]) };
  });
  const byCall = id => outcomes.find(o => o.call === id);
  const expected = session => [
    ...(scan ? [["scan", false]] : []),
    ...(restrictSession ? [["session", session === "B"]] : []),
  ];
  assert.deepEqual(byCall(readA), { session: "A", call: readA, steps: expected("A") });
  assert.deepEqual(byCall(readB), { session: "B", call: readB, steps: expected("B") });
  if (scan)
    assert.deepEqual(byCall(scanControl), { session: "A", call: scanControl, steps: [["scan", true]] });
  console.log(JSON.stringify({ entered, outcomes }, null, 2));
} finally {
  if (service?.exitCode === null && service.signalCode === null) { service.kill(); await exited; }
  fs.rmSync(root, { recursive: true, force: true });
}
