/** Attach to a live ACP CLI, then verify real Bash and Tokenless in two native prompts. */
import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { once } from "node:events";
import { closeSync, existsSync, openSync } from "node:fs";
import { copyFile, mkdir, mkdtemp, readFile, rm, symlink, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { Readable, Writable } from "node:stream";
import { fileURLToPath, pathToFileURL } from "node:url";
import { promisify } from "node:util";

const [bin, npm, output] = process.argv.slice(2).map(value => resolve(value));
const packages = createRequire(join(npm, "package.json"));
const { client, methods, ndJsonStream } = await import(pathToFileURL(packages.resolve("@agentclientprotocol/sdk")));
const fixture = new URL("./", import.meta.url);
const sdk = new URL("../../../../../sdk/typescript-adapters/deepseek-harness/src/index.mjs", fixture);
const preload = new URL("../../../../aw-adapter/native/deepseek-harness/result-preload.mjs", fixture);
const dsh = join(npm, "node_modules/.bin/dsh");
const run = promisify(execFile);
const records = async path => (await readFile(path, "utf8")).trimEnd().split("\n").map(line => JSON.parse(line));

await mkdir(output, { recursive: true });
const state = await mkdtemp(join(tmpdir(), "aw-acp-pid-"));
const config = join(state, "aw.json");
const descriptor = join(state, "descriptor.json");
const sessionCwd = join(state, "workspace");
const directories = [sessionCwd, join(state, "changed")];
const env = {
  PATH: process.env.PATH, HOME: state, DSH_HOME: join(state, "dsh-home"),
  DSH_AGENTS_HOME: join(state, "agents"), DSH_TELEMETRY_DISABLED: "1", DSH_PERMISSION_MODE: "danger-full-access",
  AW_DSH_TEST_ROOT: state, TOKENLESS_SLS_ENABLED: "0", TOKENLESS_STATS_ENABLED: "0",
};
const aw = (...args) => run(join(bin, "aw"), args, { cwd: state, env, timeout: 12000 });
const backend = join(state, "tokenless-cli");
const sample = JSON.stringify({ rows: Array.from({ length: 60 }, (_, id) => ({ id, name: "sample" })) }, null, 2);
const reports = [];

async function exercise(prepared) {
  const stderr = openSync(join(output, prepared ? "prepared.stderr" : "stock.stderr"), "w");
  const argv = prepared
    ? ["--import", preload.href, dsh, "--profile", "acp", "--patch", join(state, "patch.json")]
    : ["--profile", "acp"];
  const child = spawn(prepared ? process.execPath : dsh, argv, {
    cwd: state, env,
    stdio: ["pipe", "pipe", stderr],
  });
  closeSync(stderr);
  const exited = once(child, "exit");
  const timer = setTimeout(() => child.kill("SIGKILL"), 45000);
  try {
    const { agent } = client({ name: "aw-pid-fixture" })
      .onRequest(methods.client.session.requestPermission, async ({ params }) => {
        const allow = params.options.find(option => option.kind === "allow_once");
        return { outcome: allow ? { outcome: "selected", optionId: allow.optionId } : { outcome: "cancelled" } };
      })
      .onNotification(methods.client.session.update, async () => {})
      .connect(ndJsonStream(Writable.toWeb(child.stdin), Readable.toWeb(child.stdout)));
    const init = await agent.request(methods.agent.initialize, { protocolVersion: 1, clientCapabilities: {} });
    assert.equal(init.protocolVersion, 1);
    const connect = timeout => aw("connect", "--config", config, "--sdk-pid", String(child.pid), "--timeout-ms", timeout);
    if (!prepared) {
      await assert.rejects(connect("1200"), /sdk_control_application_not_found/);
      assert.equal(child.exitCode, null);
      reports.push({ case: "stock-acp-pid-unregistered", passed: true, state: "not_found" });
      return;
    }
    assert.equal(existsSync(join(state, "state/aw.sock")), false);
    const { sessionId } = await agent.request(methods.agent.session.new, { cwd: sessionCwd, mcpServers: [] });
    const prompt = text => agent.request(methods.agent.session.prompt, {
      sessionId, prompt: [{ type: "text", text }],
    });
    const unattached = await prompt("Read the fixture before attachment.");
    assert.equal(unattached.stopReason, "end_turn");
    const denied = await records(join(state, "tools.jsonl"));
    assert.equal(denied.length, 1);
    assert.equal(denied[0].result.isError, true);
    assert.match(JSON.stringify(denied[0].result), /AW tool policy unavailable/);
    const initial = await records(join(state, "model.jsonl"));
    assert.equal(initial.length, 2);
    assert.match(JSON.stringify(initial[1]), /AW tool policy unavailable/);
    for (const path of [join(sessionCwd, "bash-count"), join(state, "tokenless.jsonl")])
      assert.equal(existsSync(path), false);
    const attachment = JSON.parse((await connect("5000")).stdout).result;
    assert.equal(attachment.state, "completed");
    assert.equal(attachment.handle.key.owner.pid, child.pid);
    for (let turn = 1; turn <= 2; turn++) {
      const response = await prompt(`Read the fixture for turn ${turn}.`);
      assert.equal(response.stopReason, "end_turn");
    }
    await agent.request(methods.agent.session.close, { sessionId });
    const starts = await records(join(state, "policy.jsonl"));
    assert.equal(starts.length, 1);
    assert.equal(starts[0].name, "session.start");
    assert.equal(starts[0].native.seam, "bridge/runTask");
    assert.equal(starts[0].session_id, sessionId);
    assert.equal(starts[0].cwd, sessionCwd);
    const models = await records(join(state, "model.jsonl"));
    const tools = (await records(join(state, "tools.jsonl"))).slice(1);
    const posts = await records(join(state, "tokenless.jsonl"));
    assert.equal(models.length, 6);
    assert.deepEqual(models[0], []);
    assert.equal(tools.length, 2);
    assert.equal(posts.length, 2);
    for (const [i, post] of posts.entries()) {
      const call = tools[i];
      const received = models[i * 2 + 3].filter(message => message.toolCallId === call.id);
      assert.equal(received.length, 1);
      assert.equal(call.id, `call-${i * 2 + 3}`);
      assert.equal(call.result.isError, false);
      assert.deepEqual(call.args, { command: "printf x >> bash-count && cat sample.json", description: "Read the compression fixture" });
      assert.equal(await readFile(join(directories[i], "bash-count"), "utf8"), "x");
      assert.equal(post.cwd, directories[i]);
      assert.equal(post.operation, "post_tool");
      assert.equal(post.input, sample);
      assert.equal(post.result.disposition, "applied");
      assert.ok(post.result.output.length < sample.length);
      assert.equal(call.result.value.stdout.text, post.result.output);
      assert.equal(call.result.content[0].text, post.result.output);
      assert.deepEqual(received[0].content, [{ type: "text", text: post.result.output }]);
    }
    reports.push({
      case: "prepared-acp-pid-model-result", passed: true, attach_state: attachment.state,
      before_attach: { prompt: "end_turn", model_requests: 2, native_bash: 0 },
      session_starts: starts.length, distinct_directories: new Set(posts.map(post => post.cwd)).size,
      turns: 2, native_bash: tools.length, post_tool: posts.length, pre_tool: 0, model_requests: models.length - initial.length,
      original_bytes: Buffer.byteLength(sample), model_tool_bytes: posts.map(post => Buffer.byteLength(post.result.output)),
      applied_operations: posts.map(post => post.result.applied_operations),
    });
  } finally {
    clearTimeout(timer);
    child.stdin.end();
    child.kill("SIGTERM");
    const grace = setTimeout(() => child.kill("SIGKILL"), 3000);
    try { await exited; } finally { clearTimeout(grace); }
  }
}

try {
  for (const cwd of directories) {
    await mkdir(cwd);
    await writeFile(join(cwd, "sample.json"), sample);
  }
  await symlink(join(npm, "node_modules"), join(state, "node_modules"), "dir");
  await copyFile(new URL("acp-pid-model.mjs", fixture), join(state, "model.mjs"));
  await writeFile(backend, `#!${process.execPath}
const fs = require("node:fs");
const { spawnSync } = require("node:child_process");
const raw = fs.readFileSync(0);
const input = JSON.parse(raw);
const actual = spawnSync(${JSON.stringify(join(bin, "tokenless"))}, process.argv.slice(2), { input: raw, timeout: 10000 });
if (actual.status !== 0) { process.stderr.write(actual.stderr ?? "Tokenless failed"); process.exit(1); }
const { result } = JSON.parse(actual.stdout);
fs.appendFileSync(${JSON.stringify(join(state, "tokenless.jsonl"))}, JSON.stringify({ cwd: process.cwd(), operation: input.operation, input: input.input.content, result }) + "\\n");
process.stdout.write(actual.stdout);`, { mode: 0o700 });
  await writeFile(config, JSON.stringify({ apiVersion: "aw/v1alpha1", kind: "AWConfiguration", metadata: { name: "acp-pid" }, spec: {
    daemon: { startup: "on_demand", endpoint: "auto", state_dir: join(state, "state") },
    audit: { enabled: true, payload: "metadata_only" },
    execution: { guarantee: "native_hook", default_event_budget_ms: 10000 },
    agents: { dsh: { adapter: "deepseek-harness", argv: [dsh, "--profile", "acp"] } },
    providers: {
      observer: { protocol: "aw-provider/v1alpha2", config: {}, timeout_ms: 2000, max_output_bytes: 65536,
        transport: { type: "stdio", location: "agent", argv: ["python3", fileURLToPath(new URL("policy.py", fixture)), state, "start"] } },
      tokenless: { protocol: "aw-provider/v1alpha2", config: { version: 1 }, timeout_ms: 4000,
        transport: { type: "stdio", location: "agent", argv: [join(bin, "aw-provider-tokenless"), "--cli", backend, "--data-dir", join(state, "tokenless")] },
        max_output_bytes: 1048576 },
    },
    events: {
      "session.start": { enabled: true, required: true, steps: [
        { id: "start", provider: "observer", operation: "start", effects: ["observe"], on_error: "report" },
      ] },
      "tool.after": { enabled: true, required: true, steps: [
        { id: "compress", provider: "tokenless", operation: "post_tool", effects: ["replace_result"], on_error: "report" },
      ] },
    },
  } }), { mode: 0o600 });
  const offline = await aw("config", "descriptor", "--config", config, "--agent", "dsh", "--profile", "deepseek-cordis-hooks");
  await writeFile(descriptor, offline.stdout, { mode: 0o600 });
  await writeFile(join(state, "patch.json"), JSON.stringify([
    { id: "llm-deepseek", disabled: true }, { id: "session-title-llm", disabled: true },
    { insert: [
      { id: "pid-model", name: pathToFileURL(join(state, "model.mjs")).href },
      { id: "aw-deepseek", name: sdk.href, config: { configFile: config, descriptorFile: descriptor, attachTimeoutMs: 500 } },
    ] }, { id: "agent-loop", inject: ["awDeepseek"] },
    { id: "acp", inject: ["acpAppStartup", "agentLoop"] },
  ]));
  await exercise(true);
  await exercise(false);
  const status = JSON.parse((await aw("service", "status", "--config", config)).stdout).result;
  assert.equal(status.bindings, 0);
  assert.equal(status.events, 0);
  await writeFile(join(output, "results.json"), JSON.stringify(reports, null, 2) + "\n");
  console.log(JSON.stringify(reports));
} finally {
  try { if (existsSync(join(state, "state/aw.sock"))) await aw("service", "stop", "--config", config); }
  finally { await rm(state, { recursive: true, force: true }); }
}
