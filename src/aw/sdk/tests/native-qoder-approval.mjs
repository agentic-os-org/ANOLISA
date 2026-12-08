/** Real pinned SDK, Worker and AW Service, with a deterministic STEP_UP Provider. */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as pause } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { createQoderBashBridge } from "../typescript-adapters/qoder/src/index.mjs";

const [npm, binary, output] = process.argv.slice(2);
const sdkEntry = join(npm, "node_modules/@qoder-ai/qoder-agent-sdk/dist/index.js");
const provider = fileURLToPath(new URL("./qoder-approval-provider.py", import.meta.url));
const step = (operation, effect) => ({ id: operation, operation, provider: "p", effects: [effect], on_error: "block" });

async function exercise(policy, nativeDeny, timeout = false) {
  const root = await mkdtemp(join(tmpdir(), "awa-"));
  const cwd = join(root, "work"), state = join(root, "state"), configFile = join(root, "aw.json");
  await mkdir(state, { mode: 0o700 });
  await mkdir(cwd);
  const events = policy ? { "tool.before": { enabled: true, required: true,
    steps: [step("confirm", "ask"), step("wrap", "replace_input")] } } :
    { "permission.request": { enabled: true, required: true, steps: [] } };
  const config = { apiVersion: "aw/v1alpha1", kind: "AWConfiguration", metadata: { name: "approval" },
    spec: { daemon: { startup: "external", endpoint: "auto", state_dir: state },
      execution: { guarantee: "native_hook", default_event_budget_ms: 4000 },
      audit: { enabled: true, payload: "metadata_only" },
      agents: { app: { adapter: "qoder-sdk", argv: ["/bin/true"] } }, events,
      providers: { p: { protocol: "aw-provider/v1alpha1", config: {},
        transport: { type: "stdio", location: "agent", argv: ["python3", provider, root] },
        max_output_bytes: 65536, timeout_ms: 2000 } } } };
  await writeFile(configFile, JSON.stringify(config), { mode: 0o600 });
  const environment = { ...process.env };
  delete environment.QODER_PERSONAL_ACCESS_TOKEN;
  const service = spawn(binary, ["service", "serve", "--config", configFile, "--state-dir", state], { stdio: "ignore", env: environment });
  const stopped = once(service, "exit");
  let bridge;
  const command = timeout ? "node hold.mjs" : "printf x >> marker";
  const timeoutMs = timeout ? 1000 : 1000.5;
  const prompts = [], native = [], calls = [];
  try {
    const deadline = Date.now() + 8000;
    while (!existsSync(join(state, "aw.sock"))) {
      assert(service.exitCode === null && Date.now() < deadline, "AW Service failed to start");
      await pause(10);
    }
    if (timeout) await writeFile(join(cwd, "hold.mjs"), `import fs from "node:fs";
fs.writeFileSync("pid", String(process.pid));
setTimeout(() => fs.writeFileSync("marker", "late"), 20000);`);
    bridge = await createQoderBashBridge({ configFile, cwd, sdkEntry, executable: binary,
      onApprovalRequested(request) {
        prompts.push(request);
        return request.toolCall.cwd === cwd && JSON.parse(request.toolCall.rawInputJson).command === command
          ? "allow_once" : "reject_once";
      } });
    const query = await bridge.query({ prompt: `Use Bash exactly once with this JSON: {"command":"${command}","timeout":${timeoutMs}}. The timeout MUST be the exact JSON number ${timeoutMs}, including any fractional digits. Do not round or truncate it. Stop after its result or refusal. Do not retry.`,
      options: { auth: { type: "accessToken", accessToken: { envVar: "QODER_PERSONAL_ACCESS_TOKEN" } },
        model: "auto", maxTurns: 2, permissionRules: nativeDeny ? { deny: ["Bash(printf:*)"] } : { ask: [timeout ? "Bash(node:*)" : "Bash(printf:*)"] },
        ...(policy && { canUseTool: async (_name, args) => {
          native.push(args.command);
          return args.command === command ? { behavior: "allow" } : { behavior: "deny", message: "Unexpected input" };
        } }) } });
    let backgrounded = false;
    for await (const m of query) {
      if (m.type === "assistant")
        calls.push(...m.message.content.filter(block => block.type === "tool_use"));
      if (m.subtype === "background_tasks_changed" && m.tasks.length) {
        backgrounded = true;
        break;
      }
    }
    assert.equal(backgrounded, timeout);
    assert.equal(calls.length, 1);
    assert.equal(prompts.length, 1);
    assert.equal(prompts[0].event, policy ? "tool.before" : "permission.request");
    assert.equal(prompts[0].toolCall.toolCallId, calls[0].id);
    assert.equal(prompts[0].toolCall.nativeName, "Bash");
    assert.equal(calls[0].input.timeout, timeoutMs);
    assert.deepEqual(JSON.parse(prompts[0].toolCall.rawInputJson), calls[0].input);
    assert.deepEqual(native, policy && !nativeDeny ? [command] : []);
    const marker = join(cwd, "marker");
    if (timeout) {
      const pid = Number(await readFile(join(cwd, "pid"), "utf8"));
      assert(pid > 0);
      const status = await readFile(`/proc/${pid}/status`, "utf8").catch(error => {
        if (error.code !== "ENOENT") throw error;
      });
      assert(!status || /^State:\s+Z/m.test(status), "timed-out child survived Query shutdown");
    }
    if (nativeDeny || timeout) assert.equal(existsSync(marker), false);
    else assert.equal(await readFile(marker, "utf8"), policy ? "w" : "x");
  } finally {
    try { await bridge?.close(); }
    finally {
      service.kill("SIGTERM");
      await stopped;
      await rm(root, { recursive: true, force: true });
    }
  }
}
await exercise(false, false, true);
await exercise(false, false);
await exercise(true, false);
await exercise(true, true);
await mkdir(output, { recursive: true });
await writeFile(join(output, "result.json"), JSON.stringify({ sdk: "1.0.56", worker: "1.1.78",
  timeout_stopped: true, native_allow_once: true, approved_launcher_once: true, original_rule_denied: true }));
