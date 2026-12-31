/** Opt-in dispatch in a trusted, application-owned Qoder runtime process. */
import { createHash } from "node:crypto";
import { realpathSync } from "node:fs";
import Module from "node:module";
import { isAbsolute } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { configure } from "./session-storage.mjs";

const worker = "/qoder-worker-runtime.obf.mjs";
const targets = ["@qoder-ai/qoder-agent-sdk", "@qodercn-ai/qodercn-agent-sdk"]
  .map(name => `/node_modules/${name}/dist/_worker${worker}`);
let installed = false;

function field(value) {
  return typeof value === "string" && value.trim() && !value.includes("\0") && value.isWellFormed();
}

function unavailable() {
  return new Error("AW Qoder session dispatch unavailable");
}

function moduleURL(path) {
  if (typeof path !== "string" || !isAbsolute(path)) throw unavailable();
  try {
    return pathToFileURL(realpathSync(path)).href;
  } catch {
    throw unavailable();
  }
}

function digest(value) {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
}

/** Install before the worker loads. The host admits each session before submission. */
export function installQoderSessionDispatch({ runtimeSha256, launcher, resolve } = {}) {
  if (typeof Module.registerHooks !== "function")
    throw new Error("AW Qoder session dispatch requires module.registerHooks (Node.js ^22.15.0 or >=23.5.0)");
  if (installed || resolve !== undefined || !digest(runtimeSha256)) throw unavailable();
  const entry = moduleURL(process.argv[1]);
  const runtime = launcher === undefined ? entry : moduleURL(launcher?.runtimePath);
  if (!targets.some(suffix => runtime.endsWith(suffix)) ||
      (launcher !== undefined && (entry.endsWith(worker) ||
       moduleURL(launcher.path) !== entry || !digest(launcher.sha256)))) throw unavailable();

  const storage = new URL("./session-storage.mjs", import.meta.url).href;
  const sessions = new Map();
  let verified, loaded = false, closed = false, active = 0;
  const hooks = Module.registerHooks({
    load(url, context, next) {
      if (url.startsWith("file:") && fileURLToPath(url).endsWith(worker) &&
          (url !== runtime || (entry !== runtime && verified !== entry))) throw unavailable();
      const module = next(url, context);
      if (url === runtime || url === entry) {
        const expected = url === runtime ? runtimeSha256 : launcher.sha256;
        if (module.format !== "module" || !module.source ||
            createHash("sha256").update(module.source).digest("hex") !== expected)
          throw unavailable();
        verified = url;
      }
      return module;
    },
    resolve(name, context, next) {
      // Node 22.15 passes a SafeSet for CommonJS and an array for ESM.
      if (context.parentURL !== runtime ||
          (name !== "node:async_hooks" && name !== "async_hooks") ||
          [...context.conditions].includes("require"))
        return next(name, context);
      if (verified !== runtime) throw unavailable();
      loaded = true;
      return { shortCircuit: true, url: storage };
    },
  });
  configure(id => sessions.get(id));
  installed = true;
  return Object.freeze({
    get loaded() { return loaded && !closed; },
    get active() { return active; },
    bind(id, binding) {
      if (!loaded || closed || !field(id) || sessions.has(id) ||
          typeof binding?.run !== "function" || typeof binding.close !== "function")
        throw unavailable();
      let pending = 0;
      async function run(operation) {
        active++;
        pending++;
        let available = true;
        try {
          return await binding.run(() => {
            if (!available) throw unavailable();
            available = false;
            return operation();
          });
        } finally {
          available = false;
          pending--;
          active--;
        }
      }
      sessions.set(id, run);
      return () => {
        if (sessions.get(id) !== run) return;
        if (pending) throw new Error("AW Qoder session dispatch busy");
        binding.close();
        sessions.delete(id);
      };
    },
    close() {
      if (sessions.size) throw new Error("AW Qoder session dispatch busy");
      if (closed) return;
      closed = true;
      hooks.deregister();
    },
  });
}
