import {
  appendFileSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { listenRpc } from "./rpc-fixture.mjs";
import { once } from "node:events";
import { join } from "node:path";
import {
  isMainThread,
  parentPort,
  Worker,
  workerData,
} from "node:worker_threads";
import { ProfileSource } from "../src/profile-source.mjs";
import { SERVICE, SDK } from "../src/transport.mjs";

export const hook = (effects = [], failure_actions = []) => ({
  mode:
    effects.length || failure_actions.some((action) => action !== "report")
      ? "control"
      : "observe",
  effects: ["observe", ...effects],
  failure_actions,
});
export const toolRoutes = [
  {
    event: "tool.before",
    step: "before",
    on_error: "block",
    replace_input: true,
    budget_ms: 1000,
  },
  {
    event: "tool.after",
    step: "after",
    on_error: "withhold_result",
    replace_result: true,
    budget_ms: 1000,
  },
];

export const field = (from, codec = "text") => ({ from, codec });

export function target(
  qualname,
  {
    id = qualname,
    module = "profile-fixture",
    call = "sync",
    hooks = { "session.start": hook() },
    fields = {},
    ...options
  } = {},
) {
  return { id, module, qualname, call, hooks, fields, ...options };
}

export function profile(targets, options = {}) {
  return {
    version: "aw-instrumentation-profile/v1alpha1",
    id: "profile-fixture",
    origin: "builtin",
    runtime: "js",
    package: { name: "profile-fixture", versions: ">=1.0,<2" },
    targets,
    ...options,
  };
}

export function appFixture(t, files, exports = "./main.cjs") {
  const root = mkdtempSync("/tmp/aw-prof-");
  const packageRoot = join(root, "node_modules", "profile-fixture");
  mkdirSync(packageRoot, { recursive: true });
  writeFileSync(
    join(packageRoot, "package.json"),
    JSON.stringify({
      name: "profile-fixture",
      version: "1.5.2",
      exports,
    }),
  );
  for (const [name, source] of Object.entries(files))
    writeFileSync(join(packageRoot, name), source);
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return { root, packageRoot, entry: join(root, "app.mjs") };
}

export async function installProfile(t, document, options) {
  const source = await ProfileSource.probe(document, options);
  t.after(() => source.teardown());
  source.install();
  await source.verify();
  return source;
}

export async function policyFixture(t, root, hooks = [
  { event: "session.start", step: "record", budget_ms: 1000 },
], { holdCallback = false, admissionDelay = 0 } = {}) {
  const endpoint = join(root, "sock");
  const log = join(root, "facts.jsonl");
  writeFileSync(log, "");
  const worker = new Worker(new URL(import.meta.url), {
    workerData: { endpoint, log, hooks, holdCallback, admissionDelay },
  });
  t.after(() => worker.terminate().then(() => {}));
  await once(worker, "message");
  return {
    endpoint,
    worker,
    released() {
      return readFileSync(log + ".releases", "utf8").trim().split("\n").filter(Boolean);
    },
    capabilities() { return JSON.parse(readFileSync(log + ".registration")); },
    events() {
      return readFileSync(log, "utf8")
        .trim()
        .split("\n")
        .filter(Boolean)
        .map(JSON.parse);
    },
  };
}

if (!isMainThread) {
  const { endpoint, log, hooks } = workerData;
  writeFileSync(log + ".releases", "");
  const routes = { events: {}, hooks };
  const handle = { binding: { instance_id: "parent" } };
  function dispatch({ method, command, native_input: payload, close, instance_id }) {
    const clean = { code: 0, stdout: [], stderr: [] };
    switch (method) {
      case "status":
        return { sdk_protocol: SDK, sdk_control_protocol: "aw-sdk-control/v1" };
      case "sdk_control":
        return {
          application_id: "fixture",
          request: command.action === "poll" && !command.handle
            ? { state: "pending", intent: "attach", request_id: "attach" }
            : null,
        };
      case "registration":
        if (command.action === "register_sdk") {
          writeFileSync(log + ".registration", JSON.stringify(command.capabilities));
          return { state: "pending_ready", handle, routes };
        }
        return { state: command.action === "ready" ? "ready" : "released", handle };
      case "approval_next":
        return { request: null, cancelled: [] };
      case "open_scope":
        return { instance_id: "task" };
      case "scope_policy":
        return routes;
      case "acknowledge_scope":
        return {};
      case "release_instance":
        appendFileSync(log + ".releases", instance_id + "\n");
        return {};
      case "sdk_callback":
        if (close) return clean;
        appendFileSync(log, JSON.stringify(payload) + "\n");
        if (payload.text === "deny" || payload.input?.command === "blocked")
          return { ...clean, code: 2 };
        if (payload.event === "tool.before" && payload.name === "supply")
          return {
            ...clean,
            directive: {
              type: "replace_input",
              input: { command: "supplied" },
            },
          };
        if (
          payload.event === "tool.before" &&
          payload.input?.command?.startsWith("raw:")
        )
          return {
            ...clean,
            directive: {
              type: "replace_input",
              input: {
                ...payload.input,
                command: payload.input.command.replace("raw:", "safe:"),
              },
            },
          };
        if (payload.event === "tool.after") {
          const result = payload.result;
          if (result === "withhold")
            return { ...clean, directive: { type: "withhold_result" } };
          if (
            result === "replace" ||
            (Array.isArray(result) && result.includes("replace"))
          )
            return {
              ...clean,
              directive: {
                type: "replace_result",
                result: Array.isArray(result) ? ["clean"] : "clean",
              },
            };
        }
        return clean;
      default:
        throw new Error(method);
    }
  }

  const identity = { generation: "profile-test", config_revision: "1" };
  await listenRpc(endpoint, ({ operation }, socket, send) => {
    if (operation.method === "approval_next") {
      // Teardown can cancel this background poll while the reply is in flight.
      socket.on("error", (error) => {
        if (error.code !== "ECONNRESET" && error.code !== "EPIPE") throw error;
      });
    }
    const reply = { api_version: SERVICE, identity, error: null, result: dispatch(operation) };
    if (workerData.holdCallback && operation.method === "sdk_callback") {
      parentPort.postMessage(operation.close ? "draining" : "started");
      if (operation.close) parentPort.once("message", () => send(reply));
      return;
    }
    if (workerData.admissionDelay && (operation.command?.action === "ready" ||
        ["open_scope", "scope_policy", "acknowledge_scope"].includes(operation.method))) {
      setTimeout(() => send(reply), workerData.admissionDelay);
      return;
    }
    send(reply);
  });
  parentPort.postMessage("ready");
}
