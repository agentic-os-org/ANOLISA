/** Fresh direct Queries on the verified Qoder Worker, scoped to foreground Bash. */
import { createHash } from "node:crypto";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";
import { readFile, realpath } from "node:fs/promises";
import { Admission, Instance } from "../../../typescript/src/client.mjs";
import { loadConfiguration } from "../../../typescript/src/configuration.mjs";
import { hookEnvironment, queryIterator, closeQueries } from "./query.mjs";
import { verifyHookEnvironment, verifyHookSettings } from "../../../../crates/aw-adapter/native/qoder-sdk/callback.mjs";
import { bashApprovals } from "./bash-approval.mjs";

const profile = { adapter: "qoder-sdk", version: "1.0.56", entrypoint: "foreground-bash-approval" };
const events = { "tool.before": ["observe", "block", "ask", "replace_input"],
  "permission.request": ["observe", "block", "ask"] };

// A launcher may enter only the terminal permission response. An earlier rewrite
// followed by approval would display a different logical command to the user.
function install(routes) {
  const before = routes.hooks.filter(hook => hook.event === "tool.before");
  return routes.hooks.every(hook => Object.hasOwn(events, hook.event) && !hook.skill_check &&
    (!hook.replace_input || (hook === before.at(-1) && (before.length === 1 || hook.post_permission))));
}

async function loadWorker(entry) {
  const dist = dirname(entry);
  const sha = async file => createHash("sha256").update(await readFile(file)).digest("hex");
  const worker = join(dist, "_worker/qoder-worker-runtime.obf.mjs");
  if (await sha(entry) !== "e76eb037555c5b8e74c0cbe7df9071f343be8d081d4c27738cb73491bdf827c1" ||
      await sha(worker) !== "dcab64392be3381ec82c3def0ca60667f1d8c5d834733f0fc6bb028e349f83c6")
    throw Error("Unverified Qoder SDK or Worker for Bash approvals");
  return { query: (await import(pathToFileURL(entry))).query, worker };
}

export async function createQoderBashBridge({ configFile, descriptorFile, target, executable = "aw",
  cwd = process.cwd(), environment = process.env, onApprovalRequested,
  sdkEntry = createRequire(join(process.cwd(), "package.json")).resolve("@qoder-ai/qoder-agent-sdk") }) {
  if (typeof onApprovalRequested !== "function") throw Error("approval_presenter_required");
  const sdk = await loadWorker(await realpath(sdkEntry));
  const clean = hookEnvironment(environment);
  const config = await loadConfiguration({ configFile, descriptorFile, profile, target, executable,
    requiresService: true, environment: clean });
  const instance = new Instance({ endpoint: config.endpoint, target: config.target, cwd, environment: clean,
    availability: "required", onApprovalRequested, reconnectMs: 100,
    capabilities: { ...profile, events, post_permission: true },
    install });
  const pending = new Set();
  let closed = false;
  instance.start();
  return {
    async query({ prompt, options = {} }) {
      if (closed || typeof prompt !== "string" || !prompt ||
          Object.keys(options).some(key => !["cwd", "auth", "model", "maxTurns", "abortController",
            "canUseTool", "allowedTools", "disallowedTools", "permissionRules"].includes(key)))
        throw Error("Expected a fresh direct foreground Bash Query");
      const rules = structuredClone(options.permissionRules ?? {});
      if (Object.entries(rules).some(([k, v]) => !["allow", "deny", "ask"].includes(k) ||
          !Array.isArray(v) || v.some(rule => typeof rule !== "string")))
        throw Error("Invalid Bash permission rules");
      const controller = new AbortController();
      const caller = options.abortController?.signal;
      caller?.throwIfAborted();
      const admission = new Admission(instance, { events: Object.keys(events), cwd: options.cwd ?? cwd });
      let native, opening, closing, stopping;
      const finished = Promise.withResolvers();
      const close = () => {
        closing ??= (async () => {
          controller.abort();
          // A rejected stop leaves native execution unconfirmed. Keep the Scope
          // and its Instance registered instead of reporting an idle host.
          await stopping;
          finished.resolve();
          try {
            await native?.close();
            await opening?.catch(() => {});
          } finally {
            // A timeout notification can also race native shutdown.
            await stopping;
            caller?.removeEventListener("abort", abort);
            try { await admission.close(); } finally { pending.delete(close); }
          }
        })();
        return closing;
      };
      const abort = () => { close().catch(() => {}); };
      caller?.addEventListener("abort", abort, { once: true });
      pending.add(close);
      try {
        opening = (async () => {
          await admission.prepare(controller.signal);
          controller.signal.throwIfAborted();
          const task = admission.task;
          const gates = bashApprovals(task, task.cwd, controller.signal, options.canUseTool);
          // Include the separate human decision budget in the native Hook deadline.
          const route = task.routes.events["tool.before"];
          const wait = (route?.budget_ms ?? 0) + (route?.approval_timeout_ms ?? 0) *
            Math.max(1, task.routes.hooks.filter(h => h.event === "tool.before").length);
          let release;
          const ready = new Promise(resolve => { release = resolve; });
          controller.signal.addEventListener("abort", release, { once: true });
          async function* input() {
            await ready;
            if (!controller.signal.aborted) yield { type: "user", parent_tool_use_id: null,
              message: { role: "user", content: prompt } };
            // Worker EOF detaches timed-out Bash tasks. Keep control requests writable.
            await finished.promise;
            await stopping;
          }
          try {
            const env = { ...environment };
            verifyHookEnvironment(env);
            native = sdk.query({ prompt: input(), options: {
              pathToQoderCLIExecutable: sdk.worker, auth: options.auth, env,
              model: options.model, maxTurns: options.maxTurns, cwd: task.cwd,
              allowedTools: options.allowedTools && [...options.allowedTools],
              disallowedTools: options.disallowedTools && [...options.disallowedTools],
              tools: ["Bash"], settingSources: [], settings: { permissions: rules },
              includePartialMessages: true, persistSession: false, permissionMode: "default",
              canUseTool: gates.permission,
              hooks: { PreToolUse: [{ matcher: "*", timeout: Math.ceil(wait / 1000) + 10, hooks: [gates.before] }] },
            } });
            const record = native.recordInboundSessionMessage.bind(native);
            native.recordInboundSessionMessage = message => {
              try {
                gates.record(message);
                if (message.type === "system" && message.subtype === "background_tasks_changed" &&
                    message.tasks.length && !stopping) {
                  // Only one call can execute in this Worker. Stop it on native timeout.
                  stopping = native.stopTask(message.tasks[0].task_id);
                  stopping.catch(abort);
                }
                if (message.type === "result") finished.resolve();
              } catch (error) { abort(); throw error; }
              return record(message);
            };
            await native.initializationResult();
            const settings = (await native.request({ type: "get_settings" })).effective;
            verifyHookSettings(settings);
            if (Object.values(settings.hooks ?? {}).some(groups => !Array.isArray(groups) || groups.length))
              throw Error("Qoder Bash Hooks unavailable");
            controller.signal.throwIfAborted();
          } catch (error) { controller.abort(); throw error; }
          finally { controller.signal.removeEventListener("abort", release); release(); }
        })();
        await opening;
        return { close, [Symbol.asyncIterator]: () => queryIterator(native, close) };
      } catch (error) { await close(); throw error; }
    },
    async close() {
      closed = true;
      await closeQueries(pending, instance);
    },
  };
}
