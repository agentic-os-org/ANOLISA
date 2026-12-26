/** Application-owned Codex 0.166.0 stdio worker with cooperative AW admission. */
import { spawn } from "node:child_process";
import { once } from "node:events";
import { randomBytes, timingSafeEqual } from "node:crypto";
import { constants } from "node:fs";
import { chmod, mkdtemp, open, realpath, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { PassThrough } from "node:stream";
import { setTimeout as delay } from "node:timers/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { acceptsToolReply, enforcesTool, eventHooks, protectsResult, requiresBefore, selectsTool } from "./source-helpers.mjs";
import { Admission, degradesAttachment, Instance } from "./client.mjs";
import { AwError } from "./transport.mjs";
import { loadDescriptor } from "./deployment.mjs";
import { approvalGate, isApproval } from "./codex-worker-approval.mjs";
import { gatewayArgs } from "./codex-gateway.mjs";
import {
  allowed, decodeJSON, decodeNativeFrame, directCatalog, frameLimit, frameLines, frames,
  protectsResults, verifyLiveInventory, writeFrame, writeLine,
} from "./codex-worker-rpc.mjs";


export function checkUnrepresentableTool(hooks, name, approvalRequired = false) {
  if (approvalRequired || hooks.some(hook => enforcesTool(hook, name, "codex")))
    throw Error("Unrepresentable Codex tool event");
  if (hooks.some(hook => hook.shadow && selectsTool(hook.shadow, name, "codex")))
    process.stderr.write("AW shadow evaluation skipped: unrepresentable Codex tool event\n");
  else if (hooks.some(hook => hook.step === "$aw.observe"))
    process.stderr.write("AW Codex observation skipped: unrepresentable tool event\n");
}

const nativeNames = {
  "session.start": "SessionStart", "input.submit": "UserPromptSubmit",
  "tool.before": "PreToolUse", "tool.after": "PostToolUse", "turn.stop": "Stop",
};
const inputLimit = 1024 * 1024;
const failure = (id, message) => ({ id, error: { code: -32602, message } });

async function callback(socket, nonce, run) {
  let size = 0;
  const chunks = [];
  // A half-close delimits the input. Iterating a net.Socket through EOF may
  // destroy its writable side before the asynchronous decision is available.
  socket.on("data", chunk => {
    size += chunk.length;
    if (size > frameLimit + nonce.length + 17) socket.destroy(Error("Oversized Codex callback"));
    else chunks.push(chunk);
  });
  await once(socket, "end");
  const bytes = Buffer.concat(chunks);
  if (bytes.length < nonce.length + 2 || bytes[nonce.length] !== 10 ||
      !timingSafeEqual(bytes.subarray(0, nonce.length), nonce)) throw Error("Invalid Codex worker credential");
  const newline = bytes.indexOf(10, nonce.length + 1);
  if (newline < 0) throw Error("Invalid Codex callback");
  const event = bytes.toString("utf8", nonce.length + 1, newline);
  const raw = bytes.subarray(newline + 1);
  const tool = event === "tool.before" || event === "tool.after";
  if (raw.length > (tool ? frameLimit : inputLimit)) throw Error("Invalid Codex callback");
  let payload, identityOnly = event === "tool.before" && raw.length > inputLimit;
  if (!identityOnly) {
    try {
      payload = decodeJSON(raw);
    } catch (error) {
      if (!tool) throw error;
      identityOnly = true;
    }
  }
  // Never send oversized arguments or rounded MCP numbers to policy or approval.
  if (identityOnly) payload = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
  if (!Object.hasOwn(nativeNames, event) || nativeNames[event] !== payload?.hook_event_name)
    throw Error("Unexpected native Codex event");
  const { code, data } = await run(event, payload, identityOnly);
  socket.end(Buffer.concat([Buffer.from([code]), Buffer.from(data)]));
}

export async function startCodexWorker({
  configFile, descriptorFile, target, executable, awExecutable, gateway, port, modelCatalogFile,
  cwd = process.cwd(), environment = process.env, attachTimeoutMs = 5000,
  onApprovalRequested, input = process.stdin, output = process.stdout,
}) {
  if (!Number.isInteger(attachTimeoutMs) || attachTimeoutMs < 100 || attachTimeoutMs > 55000)
    throw Error("Invalid Codex attach timeout");
  const interactive = typeof onApprovalRequested === "function";
  if (onApprovalRequested !== undefined && !interactive) throw Error("Invalid Codex approval presenter");
  const profile = { adapter: "codex", version: "0.166.0",
    entrypoint: interactive ? "gateway-approval-worker" : "gateway-worker" };
  const configured = await loadDescriptor({ configFile, descriptorFile, target, profile, requiresService: true });
  const nativeFallback = configured.availability === "native_fallback" && !!configured.toolPolicy;
  const provider = gateway.provider;
  const selector = `model_provider=${JSON.stringify(provider)}`;
  const args = ["app-server", "--listen", "stdio://", "-c", selector,
    ...gatewayArgs(port, gateway)];
  cwd = await realpath(cwd);
  const aw = await realpath(awExecutable);
  const codex = await realpath(executable);
  const events = { "session.start": ["observe"], "turn.stop": ["observe"],
    "tool.before": ["observe", "block"], "tool.after": ["observe", "replace_result"] };
  if (interactive) {
    events["tool.before"].push("ask");
    events["permission.request"] = ["observe", "block", "ask"];
  }
  if (configured.inputEnabled) events["input.submit"] = ["observe", "block"];

  // mkdtemp creates a 0700 directory before bind; keep the Unix path short.
  const directory = await mkdtemp("/tmp/aw-codex-");
  const path = join(directory, "hooks.sock");
  const nonce = Buffer.from(randomBytes(32).toString("hex"));
  const threads = new Map(), pending = new Map(), clients = new Set(), sockets = new Set();
  const approvals = interactive && approvalGate(threads, cwd);
  const reverse = new Set();
  const admissions = new Set();
  let child, pgid, exited, catalogPath, closing, initialized = false, closingRequested = false;
  const incoming = new PassThrough();
  const inputError = error => incoming.destroy(error);
  const stopped = Promise.withResolvers();
  const outputError = error => stopped.reject(error);
  let starting, threadCount = 0, sequence = 0;
  let starts = Promise.resolve();
  const server = createServer({ allowHalfOpen: true }, socket => {
    sockets.add(socket);
    socket.on("error", () => {});
    socket.once("close", () => sockets.delete(socket));
    const timer = setTimeout(() => socket.destroy(), 57000);
    socket.once("close", () => clearTimeout(timer));
    callback(socket, nonce, async (event, payload, identityOnly) => {
      try {
        return await handleHook(event, payload, identityOnly);
      } catch (error) {
        if (event === "session.start" || event === "turn.stop") {
          process.stderr.write("AW Codex lifecycle observation unavailable\n");
          return { code: 0, data: "{}" };
        }
        throw error;
      }
    }).catch(() => socket.destroy());
  });
  server.maxConnections = 128;

  async function handleHook(event, payload, identityOnly) {
    const id = payload.session_id;
    if (payload.cwd !== cwd || typeof id !== "string" || !id.trim() || Buffer.byteLength(id) > 512)
      throw Error("Invalid Codex callback identity");
    let admission = threads.get(id)?.admission;
    // Codex can dispatch SessionStart before returning the fresh thread ID.
    if (!admission && event === "session.start" && starting && !threads.has(id) &&
        (!starting.id || starting.id === id)) {
      starting.id = id;
      admission = starting.admission;
    }
    if (!admission) {
      if (nativeFallback && (threads.get(id)?.active || starting)) return { code: 0, data: "{}" };
      if (event === "input.submit" && threads.get(id)?.active && !configured.inputEnabled) return { code: 0, data: "{}" };
      throw Error("Unadmitted Codex session");
    }
    if (event === "turn.stop" && payload.stop_hook_active === true) return { code: 0, data: "{}" };
    const { task } = admission;
    const name = payload.tool_name;
    const tool = event === "tool.before" || event === "tool.after";
    if (tool && (typeof name !== "string" || !name.trim() || Buffer.byteLength(name) > 512))
      throw Error("Invalid Codex tool identity");
    const hooks = eventHooks(task.routes.hooks, event, name, "codex");
    if (identityOnly) {
      checkUnrepresentableTool(hooks, name, interactive && event === "tool.before");
      return { code: 0, data: "{}" };
    }
    const replacementStep = task.routes.events["tool.after"]?.replacement_step;
    const protects = hook => protectsResult(hook, name, "codex", replacementStep);
    function unavailable() {
      // The verified exclusive PostToolUse command withholds locally on socket failure.
      // A result policy alone therefore needs no dispatch veto for this admitted turn.
      if ((event === "tool.before" && (interactive ||
          hooks.some(hook => requiresBefore(hook, name, "codex") ||
            (task.routes.require_final_input && enforcesTool(hook, name, "codex"))))) ||
          (event === "tool.after" && hooks.some(protects)) || (event === "input.submit" && hooks.length))
        throw Error("Codex Task unavailable");
      return { code: 0, data: "{}" };
    }
    if (!admission.attached) return unavailable();
    if (approvals && event === "tool.before") {
      await approvals.preTool(payload);
      return { code: 0, data: "{}" };
    }
    if (!hooks.length) return { code: 0, data: "{}" };
    // The Service bounds correlations in this turn's Scope and retires them on release.
    const deadline = AbortSignal.timeout((task.routes.events[event]?.budget_ms ?? 0) + 1000);
    for (const hook of hooks) {
      let response;
      try {
        response = await task.invoke(hook, payload, deadline);
      } catch {
        process.stderr.write("AW Codex callback unavailable\n");
        return unavailable();
      }
      const { code, stdout, stderr } = response;
      if (code !== 2 && stderr.length) process.stderr.write(stderr);
      if (tool && !acceptsToolReply(hook, name, "codex")) continue;
      if (code === 2) return { code, data: stderr };
      const reply = JSON.parse(stdout);
      if (reply.continue === false && (protects(hook) || hook.step === replacementStep && hook.replace_result) && typeof reply.reason === "string") {
        if (hook !== hooks.at(-1)) await task.closeEvent(hook, payload);
        return { code: 0, data: stdout };
      }
      if (Object.keys(reply).length) throw Error("Unexpected native Codex decision");
    }
    return { code: 0, data: "{}" };
  }

  function native(frame) {
    if (pending.size >= 128 || closingRequested) throw Error("Codex RPC unavailable");
    const { promise, resolve, reject } = Promise.withResolvers();
    const timer = setTimeout(() => {
      const error = Error("Codex RPC deadline exceeded");
      reject(error);
      // Inventory reads have no native side effects. A late reply can be discarded.
      if (typeof frame.id !== "string") stopped.reject(error);
    }, frame.method === "thread/start" || frame.method === "turn/start" ? 60000 : 8000);
    promise.catch(() => {}); // A write failure may arrive after child shutdown.
    pending.set(frame.id, { resolve, reject });
    return (async () => {
      try {
        await writeFrame(child.stdin, frame);
        return await promise;
      } finally {
        clearTimeout(timer);
        pending.delete(frame.id);
      }
    })();
  }

  async function query(method, params) {
    const reply = await native({ id: `aw-${++sequence}`, method, params });
    if (reply.error) throw Error("Codex rejected inventory query");
    return reply.result;
  }

  function inventory(routes, threadId, revision) {
    return verifyLiveInventory(query, routes, {
      cwd, provider, aw, catalogPath, interactive, guardOnly: routes === guarded,
    }, threadId, revision);
  }

  const instance = new Instance({
    ...configured, cwd, environment, onApprovalRequested, reconnectMs: 100, timeoutMs: 6000,
    capabilities: { ...profile, events, failure_actions: { "tool.after": ["withhold_result"] } },
    async install(routes) {
      if (!initialized || closingRequested || !routes.native_argv ||
          routes.native_argv.at(-1) !== selector || await realpath(routes.native_argv[0]) !== codex) return false;
      await inventory(routes);
      return !closingRequested;
    },
  });

  // Without a current policy, allow conversation only behind a verified native
  // veto. UserPromptSubmit still owns configured input decisions.
  const guarded = { events: { "tool.before": {}, ...(configured.inputEnabled && { "input.submit": {} }) },
    require_final_input: true };

  function openAdmission() {
    const admission = new Admission(instance, { events: Object.keys(events), timeoutMs: attachTimeoutMs, toolPolicy: configured.toolPolicy });
    admissions.add(admission);
    return admission;
  }
  async function release(admission) {
    if (!admission) return;
    await admission.closeAttached();
    admissions.delete(admission);
  }

  async function finishTurn(thread) {
    const admission = thread.admission;
    thread.abort?.abort();
    thread.calls?.clear();
    thread.turnId = undefined;
    thread.admission = undefined;
    thread.active = false;
    await release(admission);
  }

  async function startThread(frame) {
    if (threadCount >= 1024) throw Error("Codex thread limit");
    const admission = openAdmission();
    try {
      const routes = await admission.prepareAttached();
      if (!routes && !nativeFallback && !catalogPath) throw Error("Codex direct tool mode unverified");
      // SessionStart has no originating RPC ID. Serialize only native thread
      // creation; concurrent requests share the same bounded attachment wait.
      const create = starts.then(async () => {
        if (threadCount >= 1024 || closingRequested)
          throw Error("Codex thread unavailable");
        starting = { admission: routes ? admission : undefined };
        try {
          // Bind the verified environment even if project configuration is reloaded.
          const config = { ...frame.params?.config, "shell_environment_policy.inherit": "none",
            "shell_environment_policy.experimental_use_profile": false };
          if (interactive || (routes ? protectsResults(routes) : !nativeFallback)) {
            config["features.code_mode"] = false;
            config["features.code_mode_only"] = false;
          }
          frame.params = { ...frame.params, config };
          const reply = await native(frame);
          if (reply.error) return reply;
          const id = reply.result?.thread?.id;
          if (typeof id !== "string" || !id || threads.has(id) || (starting.id && starting.id !== id))
            throw Error("Unexpected Codex thread identity");
          threadCount++;
          if (routes || !nativeFallback) await inventory(routes ?? guarded, id);
          if (routes && !routes.policy_revision) throw Error("Missing Codex Task revision");
          threads.set(id, { admission: routes ? admission : undefined, revision: routes?.policy_revision });
          return reply;
        } finally {
          starting = undefined;
        }
      });
      starts = create.catch(() => {});
      const reply = await create;
      if (reply.error || !routes) await release(admission);
      return reply;
    } catch (error) {
      await release(admission);
      throw error;
    }
  }

  async function dispatch(frame) {
    if (frame.method === "initialize") {
      if (initialized) return failure(frame.id, "Codex already initialized");
      // The guard needs the experimental inventory RPCs even for a basic client.
      frame.params.capabilities = { ...frame.params.capabilities, experimentalApi: true };
      const reply = await native(frame);
      if (reply.error) return reply;
      if (!reply.result?.userAgent?.startsWith(`${frame.params.clientInfo.name}/0.166.0 `))
        return failure(frame.id, "Codex gateway worker requires 0.166.0");
      await writeFrame(child.stdin, { method: "initialized" });
      initialized = true;
      instance.listen();
      return reply;
    }
    if (!initialized) return failure(frame.id, "Initialize Codex first");
    if (frame.method === "thread/start") return startThread(frame);
    if (frame.method === "turn/start") {
      const thread = threads.get(frame.params.threadId);
      if (thread.active) return failure(frame.id, "Codex turn already active");
      thread.active = true;
      if (interactive) {
        thread.abort = new AbortController();
        thread.started = new EventTarget();
        thread.calls = new Map();
      }
      thread.admission ??= openAdmission();
      try {
        let routes = await thread.admission.prepareAttached();
        if (routes) {
          const task = thread.admission.task;
          // Fence a lost or replaced service before its control poll notices.
          let current;
          try {
            current = await task.call({ method: "scope_policy", instance_id: task.binding.instance_id });
          } catch (error) {
            // A deployment fault degrades this turn to the verified native veto.
            if (!(error instanceof AwError && (error.unavailable || error.code === "stale_service")) &&
                !degradesAttachment(instance, error))
              throw error;
            routes = undefined;
          }
          if (routes) {
            if (!current?.policy_revision || current.policy_revision !== routes.policy_revision)
              throw Error("Codex Task revision unavailable");
            await inventory(current, frame.params.threadId, thread.revision);
            thread.revision ??= routes.policy_revision;
          }
        }
        if (!routes) {
          await release(thread.admission);
          thread.admission = undefined;
          if (!nativeFallback) await inventory(guarded, frame.params.threadId);
        }
        const reply = await native(frame);
        if (reply.error) await finishTurn(thread);
        return reply;
      } catch (error) {
        await finishTurn(thread);
        throw error;
      }
    }
    if (interactive && frame.method === "turn/interrupt") {
      const thread = threads.get(frame.params.threadId);
      const interrupt = () => {
        if (thread.turnId === frame.params.turnId) thread.abort.abort();
      };
      if (thread?.active && thread.turnId === undefined) {
        thread.started.addEventListener("started", interrupt, { once: true, signal: thread.abort.signal });
      } else if (thread?.active) interrupt();
    }
    return native(frame);
  }

  async function fromClient() {
    const inflight = new Set();
    for await (const frame of frames(incoming)) {
      if (closingRequested) break;
      if (!Object.hasOwn(frame, "id")) {
        if (frame.method !== "initialized" || !initialized || !allowed(frame, cwd, provider, threads, interactive))
          throw Error("Invalid Codex client notification");
        continue;
      }
      if (clients.has(frame.id)) throw Error("Duplicate Codex request ID");
      if (!Number.isSafeInteger(frame.id) || clients.size >= 128 ||
          !allowed(frame, cwd, provider, threads, interactive)) {
        await writeFrame(output, failure(frame.id, "Outside AW fixed-thread contract"));
        continue;
      }
      clients.add(frame.id);
      const request = dispatch(frame).catch(() => failure(frame.id, "Codex admission failed"))
        .then(reply => writeFrame(output, reply)).finally(() => clients.delete(frame.id));
      inflight.add(request);
      request.then(() => inflight.delete(request), outputError);
      if (frame.method === "initialize") await request;
    }
    let timer;
    try {
      await Promise.race([Promise.all(inflight), new Promise((_, reject) => {
        timer = setTimeout(() => reject(Error("Codex stdio drain deadline exceeded")), 5000);
      })]);
    } finally {
      clearTimeout(timer);
    }
  }

  async function fromNative() {
    for await (const line of frameLines(child.stdout)) {
      const frame = decodeNativeFrame(line);
      if (Object.hasOwn(frame, "id")) {
        if (Object.hasOwn(frame, "method")) {
          if (approvals && isApproval(frame.method)) {
            if (reverse.has(frame.id) || reverse.size >= 128) throw Error("Invalid Codex reverse request");
            reverse.add(frame.id);
            approvals.permission(frame.method, frame.params).catch(() => "decline")
              .then(decision => writeFrame(child.stdin, { id: frame.id, result: { decision } }))
              .finally(() => reverse.delete(frame.id)).catch(outputError);
            continue;
          }
          await writeFrame(child.stdin, { id: frame.id, error: { code: -32601, message: "Unsupported server request" } });
        } else {
          const request = pending.get(frame.id);
          if (!request && typeof frame.id === "string" && /^aw-[1-9]\d*$/.test(frame.id) &&
              Number(frame.id.slice(3)) <= sequence) continue;
          if (!request) throw Error("Unknown native Codex response");
          request.resolve(frame);
        }
      } else {
        if (interactive && frame.method === "turn/started") {
          const thread = threads.get(frame.params?.threadId);
          if (!thread?.active || thread.turnId || typeof frame.params.turn?.id !== "string")
            throw Error("Unexpected Codex turn identity");
          thread.turnId = frame.params.turn.id;
          thread.started.dispatchEvent(new Event("started"));
        }
        if (interactive && frame.method === "item/completed") {
          const thread = threads.get(frame.params?.threadId);
          const id = frame.params?.item?.id;
          if (thread?.turnId === frame.params?.turnId && thread.calls?.has(id)) thread.calls.set(id, null);
        }
        if (frame.method === "turn/completed") {
          const thread = threads.get(frame.params?.threadId);
          if (interactive && thread?.turnId !== frame.params?.turn?.id) throw Error("Unexpected completed turn");
          if (thread?.active) await finishTurn(thread);
        }
        await writeLine(output, line);
      }
    }
    if (!closingRequested) throw Error("Codex app-server closed");
  }

  async function drainGroup() {
    if (!pgid) return;
    for (const signal of ["SIGTERM", "SIGKILL"]) {
      try { process.kill(-pgid, signal); } catch (error) {
        if (error.code === "ESRCH") return;
        throw error;
      }
      const deadline = performance.now() + 1000;
      do {
        await delay(20);
        try { process.kill(-pgid, 0); } catch (error) {
          if (error.code === "ESRCH") return;
          throw error;
        }
      } while (performance.now() < deadline);
    }
    throw Error("Codex process group did not exit");
  }

  function close() {
    closingRequested = true;
    stopped.resolve();
    return closing ??= (async () => {
      input.off("error", inputError);
      output.off("error", outputError);
      input.unpipe(incoming);
      incoming.destroy();
      for (const thread of threads.values()) thread.abort?.abort();
      for (const admission of admissions) admission.cancel();
      for (const request of pending.values()) request.reject(Error("Codex worker closed"));
      for (const socket of sockets) socket.destroy();
      try {
        if (child) {
          child.stdin.destroy();
          child.stdout.destroy();
          await drainGroup();
          await exited;
        }
      } finally {
        try {
          await Promise.all([...admissions].map(release));
        } finally {
          try { await instance.closeAttached(); } finally {
            if (server.listening) await new Promise(resolve => server.close(resolve));
            await rm(directory, { force: true, recursive: true });
          }
        }
      }
    })();
  }

  try {
    server.listen(path);
    await once(server, "listening");
    await chmod(path, 0o600);
    if (modelCatalogFile) {
      const file = await open(modelCatalogFile, constants.O_RDONLY | constants.O_NONBLOCK);
      try {
        const info = await file.stat();
        if (!info.isFile() || info.size > frameLimit) throw Error("Invalid Codex model catalog");
        const bytes = await file.readFile();
        if (bytes.length > frameLimit) throw Error("Invalid Codex model catalog");
        const path = join(directory, "models.json");
        if (directCatalog(decodeJSON(bytes))) catalogPath = path;
        await writeFile(path, bytes, { mode: 0o600 });
        args.push("-c", `model_catalog_json=${JSON.stringify(path)}`);
      } finally { await file.close(); }
    }
    child = spawn(codex, args, { cwd, detached: true, stdio: ["pipe", "pipe", "inherit"], env: {
      ...environment, CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED: "1",
      AW_CODEX_CONFIG: `unix:${path}`, AW_CODEX_BINARY: aw, AW_CODEX_WORKER_NONCE: nonce.toString(),
      AW_CODEX_LIFECYCLE: fileURLToPath(new URL("./codex-worker-lifecycle.py", import.meta.url)),
    } });
    pgid = child.pid;
    exited = new Promise(resolve => child.once("close", resolve));
    child.stdin.on("error", () => {});
    await once(child, "spawn");
    input.on("error", inputError);
    output.on("error", outputError);
    input.pipe(incoming);
    const done = Promise.race([stopped.promise, fromClient(), fromNative()]).finally(close);
    done.catch(() => {}); // close() callers can observe completion without consuming done.
    return { done, close, ...(interactive && { gateToolCall: approvals.gateToolCall }) };
  } catch (error) {
    await close();
    throw error;
  }
}
