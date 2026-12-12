/** Exercise native commit, cancellation and abort paths in a pinned Pi worker. */
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { runWorker } from "../../../../aw-adapter/native/pi/resident.mjs";
import { Scope } from "../../../../aw-adapter/native/pi/scope.mjs";

const root = join(resolve(process.argv[2]), "node_modules/@earendil-works");
const load = path => import(pathToFileURL(join(root, path)));
const sdk = await load("pi-coding-agent/dist/index.js");
const core = await load("pi-agent-core/dist/index.js");
const { EventStream } = await load("pi-ai/dist/compat.js");
const version = JSON.parse(readFileSync(join(root, "pi-coding-agent/package.json"))).version;
assert.equal(version, "1.3.0");
const model = {
  id: "offline", name: "offline", provider: "openai", api: "openai-responses",
  baseUrl: "http://127.0.0.1:1", reasoning: false, input: ["text"],
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 8192, maxTokens: 256,
};
const summary = "offline summary";
const cases = [];
async function exercise(cwd, checked, trigger) {
  const observed = [];
  const commits = [];
  let manager;
  let inject = false;
  const requests = [];
  const inputs = [];
  let closes = 0;
  let mode = "manual";
  const reached = Promise.withResolvers();
  const resume = Promise.withResolvers();
  const hooks = [{ event: "compact.before", step: "observer", on_error: "report",
    include_compaction_context: true, budget_ms: 1000 }];
  hooks.push({ event: "compact.after", step: "commit", on_error: "report", budget_ms: 1000 });
  if (trigger === "overflow") hooks.shift(); // Subscribe to commits alone.
  if (checked) hooks.push({ event: "input.submit", step: "input", on_error: "block", budget_ms: 1000 });
  const scope = new Scope({});
  // Substitute only the CLI transport. Scope validation and cancellation are live.
  scope.command = async (action, value, timeout, hook) => {
    let stdout = "";
    if (action === "open") stdout = "{}";
    if (action === "activate") stdout = JSON.stringify({ invocations: { invocations_per_binding: 8 },
      watch: { policy_revision: "a".repeat(64), interval_ms: 2000 } });
    if (action === "close") closes++;
    if (action === "invoke" && !hook.close_event) {
      const payload = JSON.parse(value.native_input);
      if (hook.event === "input.submit") inputs.push(payload.text);
      else if (hook.event === "compact.before") observed.push(payload);
      else {
        assert.equal(payload.event, "compact.after");
        assert.equal(payload.session_id, manager.getSessionId());
        assert(!("compaction_context" in payload));
        assert(!value.native_input.includes(summary));
        const { id, context_revision: revision, trigger: kind } = payload.compaction;
        assert.equal(kind, trigger === "threshold" || trigger === "overflow" ? "automatic" : "manual");
        if (trigger !== "overflow") assert.equal(id, observed.at(-1).compaction.id);
        const disk = readFileSync(manager.getSessionFile(), "utf8").trim().split("\n").map(JSON.parse);
        assert.equal(disk.at(-1).id, revision);
        assert.equal(disk.at(-1).type, "compaction");
        assert.equal(manager.buildSessionProjection().entries[0].sourceEntry.id, revision);
        commits.push(revision);
      }
    }
    return { code: 0, stdout: Buffer.from(stdout) };
  };
  await runWorker({
    async createSession() {
      const settingsManager = sdk.SettingsManager.inMemory({ defaultThinkingLevel: "off",
        compaction: { enabled: true, reserveTokens: 1024, keepRecentTokens: 16 }, retry: { enabled: false } });
      const sessionManager = sdk.SessionManager.create(cwd, join(cwd, "records"));
      manager = sessionManager;
      const extension = pi => pi.on("session_before_compact", async event => {
        if (mode === "cancel") return { cancel: true };
        if (mode === "abort") {
          reached.resolve();
          await resume.promise;
        }
        return { compaction: { summary, firstKeptEntryId: event.preparation.firstKeptEntryId,
          tokensBefore: event.preparation.tokensBefore } };
      });
      const resourceLoader = new sdk.DefaultResourceLoader({ cwd, agentDir: cwd, settingsManager,
        noExtensions: true, noSkills: true, noPromptTemplates: true, noThemes: true,
        noContextFiles: true, extensionFactories: [extension] });
      await resourceLoader.reload();
      const authPath = join(cwd, "auth.json");
      writeFileSync(authPath, JSON.stringify({ openai: { type: "api_key", key: "fixture" } }));
      const modelRuntime = await sdk.ModelRuntime.create({ authPath, modelsPath: null,
        refreshOnCreate: false, allowModelNetwork: false });
      const { session } = await sdk.createAgentSession({ cwd, agentDir: cwd, settingsManager,
        modelRuntime, sessionManager, model, tools: [], resourceLoader });
      session.agent.streamFunction = (_model, context) => {
        requests.push(JSON.stringify(context.messages));
        const overflow = inject && trigger === "overflow";
        const tokens = inject && trigger === "threshold" ? 7500 : 80;
        inject = false;
        const message = { role: "assistant", api: model.api, provider: model.provider, model: model.id,
          content: [{ type: "text", text: "offline response" }], stopReason: overflow ? "error" : "stop",
          ...(overflow && { errorMessage: "maximum context length exceeded" }),
          usage: { input: tokens, output: 5, cacheRead: 0, cacheWrite: 0, totalTokens: tokens + 5,
            cost: { ...model.cost, total: 0 } }, timestamp: Date.now() };
        const stream = new EventStream(e => ["done", "error"].includes(e.type), e => e.message ?? e.error);
        stream.push(overflow ? { type: "error", reason: "error", error: message } : { type: "done", reason: "stop", message });
        stream.end();
        return stream;
      };
      const convert = session.agent.convertToLlm;
      session.agent.convertToLlm = function (messages) {
        const result = convert.call(this, messages);
        if (mode === "tamper") result.find(msg => msg.role === "user").content[0].text = "changed summary";
        return result;
      };
      await session.bindExtensions({});
      return { session };
    },
    async runWorker({ withSession }) {
      await withSession({ cwd }, async session => {
        for (let n = 0; n < 3; n++) await session.prompt("fixture input ".repeat(16));
        const entries = () => session.sessionManager.getBranch().filter(row => row.type === "compaction");
        if (trigger) {
          if (trigger === "repeat") {
            await session.compact();
            await session.prompt("followup after compact");
            await session.prompt("another message ".repeat(16));
            await session.compact();
            assert.equal(new Set(observed.map(row => row.compaction.id)).size, 2);
          } else {
            inject = true;
            await session.prompt("trigger");
            if (trigger === "overflow") assert.ok(requests.at(-1).includes(summary));
          }
          assert.equal(commits.length, trigger === "repeat" ? 2 : 1);
          assert.deepEqual(commits, entries().map(row => row.id));
          await session.prompt("after commit");
          assert.ok(requests.at(-1).includes(summary));
          return;
        }
        await session.compact();
        assert.equal(entries().length, 1);
        assert.equal(observed.length, 1);
        assert.equal(observed[0].compaction.trigger, "manual");
        assert.equal(observed[0].compaction_context.scope, "selected");
        assert.ok(observed[0].compaction_context.messages.length);
        await session.prompt("followup after compact");
        assert.ok(requests.at(-1).includes(summary));
        await session.prompt("another message ".repeat(16));
        mode = "cancel";
        await assert.rejects(session.compact(), /cancelled/);
        assert.equal(entries().length, 1);
        await session.prompt("followup after cancel");
        assert.ok(requests.at(-1).includes("followup after cancel"));
        assert.equal(inputs.length, checked ? 6 : 0);
        if (checked) {
          mode = "tamper";
          await assert.rejects(session.prompt("attempt rewrite"), /forbids changing user content/);
          assert.equal(requests.length, 6);
          await assert.rejects(session.prompt({ text: "not a string" }), /requires session.prompt text input/);
          assert.equal(inputs.length, 7);
        }
        mode = "abort";
        const pending = assert.rejects(session.compact(), /cancelled/);
        await reached.promise;
        const cancelled = session.abort();
        resume.resolve();
        await Promise.all([pending, cancelled]);
        assert.equal(entries().length, 1);
        assert.equal(observed.length, 3);
        assert.deepEqual(commits, [entries()[0].id]);
        assert.equal(new Set(observed.map(row => row.compaction.id)).size, 3);
        await assert.rejects(session.prompt("closed"), /AW task is closed/);
        assert.equal(requests.length, 6);
      });
    },
  }, sdk, core, [], { startup: { hooks }, createScope: () => scope, ready: async () => {} });
  assert.equal(closes, 1);
  if (trigger) return commits.length;
  cases.push({ name: checked ? "with-input" : "compact-only", attempts: observed.length, prompts: requests.length, closes });
}
const cwd = mkdtempSync(join(tmpdir(), "aw-pi-compact-"));
try {
  for (const checked of [false, true]) await exercise(cwd, checked);
  const committed = {};
  for (const trigger of ["repeat", "threshold", "overflow"]) {
    committed[trigger] = await exercise(cwd, false, trigger);
  }
  const report = JSON.stringify({ version, passed: true, cases, committed });
  mkdirSync(dirname(process.argv[3]), { recursive: true });
  writeFileSync(process.argv[3], report);
  console.log(report);
} finally {
  rmSync(cwd, { recursive: true, force: true });
}
