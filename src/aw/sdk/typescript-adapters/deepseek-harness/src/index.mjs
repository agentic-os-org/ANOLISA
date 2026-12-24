/** Application-owned Cordis profile with one immutable AW Task per Bridge request. */
import { Admission, AwError, Instance } from "../../../typescript/src/client.mjs";
import { loadConfiguration } from "../../../typescript/src/configuration.mjs";
import { identity, installTools, observeSessionStart, validatePolicy } from "../../../../crates/aw-adapter/native/deepseek-harness/hooks.mjs";
import { parseDirective } from "../../../../crates/aw-adapter/native/deepseek-harness/callback.mjs";
import { installNativeTurns } from "./native-turns.mjs";
import { approvalBinding, createApprovals } from "./approvals.mjs";

const baseProfile = Object.freeze({
  adapter: "deepseek-harness", version: "cordis-hooks/v1", entrypoint: "cordis",
});

export const name = "aw-deepseek-cordis";
export const inject = ["tools", "workingDirectory"];

export async function apply(ctx, options) {
  const bridge = await createBridge(options, installNativeTurns);
  bridge.plugin.apply(ctx);
}

export function createDeepSeekBridge(options) {
  return createBridge(options);
}

async function createBridge({
  configFile, descriptorFile, target, executable, attachTimeoutMs = 5000,
  onApprovalRequested, acpClient,
}, installTurns) {
  if (!Number.isInteger(attachTimeoutMs) || attachTimeoutMs < 100 || attachTimeoutMs > 60000)
    throw new AwError("invalid_attach_timeout");
  if (acpClient && !onApprovalRequested)
    throw new AwError("deepseek_approval_mode_invalid");
  const approvals = onApprovalRequested && createApprovals(acpClient ? "acp" : "cordis");
  const profile = approvals ? { ...baseProfile, version: "0.2.1-rc.5" } : baseProfile;
  const configured = await loadConfiguration({
    configFile, descriptorFile, target, executable, profile, requiresService: true,
  });
  const events = { "session.start": ["observe"], "tool.before": ["observe", "block"], "tool.after": ["observe", "replace_result"] };
  if (approvals) {
    events["tool.before"].push("ask");
    events["permission.request"] = ["observe", "block", "ask"];
  }
  if (configured.inputEnabled) events["input.submit"] = ["observe", "block"];
  const supported = Object.keys(events);
  const sessions = new Map();
  const started = new Set();
  let installed = false;
  let closed = false;
  let acpConnection;
  const instance = new Instance({
    ...configured, onApprovalRequested,
    reconnectMs: 100,
    timeoutMs: 6000,
    capabilities: { ...profile, events, failure_actions: { "tool.after": ["withhold_result"] } },
    install(routes) {
      validatePolicy({ hooks: routes.hooks, replacement_step: routes.events?.["tool.after"]?.replacement_step });
      const connected = !acpClient || acpConnection?.signal.aborted === false;
      return installed && !closed && connected && routes.hooks.every(hook => Object.hasOwn(events, hook.event));
    },
  });
  if (acpClient) {
    acpClient.onRequest("session/request_permission", ({ params, signal }) =>
      approvals.requestPermission(params, signal));
    acpClient.onConnect(connection => {
      if (acpConnection || closed) connection.close();
      else acpConnection = connection;
    });
  }
  let closing;
  const close = () => {
    closed = true;
    started.clear();
    return closing ??= instance.closeAttached();
  };
  const bridge = {
    plugin: {
      name,
      inject: approvals ? ["tools", "approval", "workingDirectory"] : ["tools"],
      apply(ctx) {
        if (installed || closed) throw new AwError("deepseek_bridge_unavailable");
        const interactive = approvals?.install(ctx, id => closed ? null : sessions.get(id));
        const dispose = installTools(ctx, (sessionId, { forPublication = false } = {}) => {
          const binding = sessions.get(sessionId);
          if (!binding || closed) throw new AwError("deepseek_task_required");
          if (!forPublication) binding.signal?.throwIfAborted();
          return binding;
        }, { inputEnabled: configured.inputEnabled, resultGate: true, cooperative: true, approvals: interactive });
        const drain = installTurns?.(ctx, bridge.runTask);
        ctx.effect(() => async () => {
          installed = false;
          try { await drain?.(); }
          finally {
            interactive?.dispose();
            dispose();
            await close();
          }
        });
        installed = true;
        instance.listen();
        ctx.provide("awDeepseek", {});
      },
    },
    async runTask(sessionId, work, { signal, cwd } = {}) {
      identity(sessionId, "session id");
      if (sessions.has(sessionId)) throw new AwError("deepseek_session_busy");
      if (!installed || closed) throw new AwError("deepseek_bridge_unavailable");
      if (acpClient) {
        if (!acpConnection) throw new AwError("deepseek_acp_connection_required");
        signal = AbortSignal.any([acpConnection.signal, signal].filter(Boolean));
      }
      const callbacks = new Set();
      const admission = new Admission(instance, {
        events: supported, timeoutMs: attachTimeoutMs, cwd, toolPolicy: configured.toolPolicy,
      });
      sessions.set(sessionId, null);
      try {
        const snapshot = await admission.prepareAttached(signal);
        signal?.throwIfAborted();
        // A new turn cannot borrow a previous turn's selectors after a policy update.
        const { hooks, events: routes, explicit_hooks } = snapshot ?? admission.startupRoutes ?? { hooks: [], events: {} };
        const replacementStep = routes["tool.after"]?.replacement_step;
        const binding = {
          unknown: !snapshot && !admission.startupRoutes,
          available: () => admission.attached,
          explicit_hooks, hooks, signal, replacement_step: replacementStep,
          ...(approvals && approvalBinding(hooks, routes)),
          async decide(snapshot, reason, requestSignal) {
            for (const hook of hooks.filter(h => h.event === "permission.request")) {
              const result = await this.invoke(hook, { ...snapshot, event: hook.event, reason }, requestSignal);
              if (result.block) return result.cancelled ? "cancelled" : "reject_once";
            }
            return "allow_once";
          },
          async invoke(hook, payload, executionSignal) {
            if (!admission.attached || closed || sessions.get(sessionId) !== binding) throw new AwError("deepseek_task_closed");
            const signals = [signal, executionSignal].filter(Boolean);
            const callback = admission.invoke(hook, payload, AbortSignal.any(signals));
            callbacks.add(callback);
            const result = await callback.finally(() => callbacks.delete(callback));
            if (!admission.attached) throw new AwError("deepseek_task_unavailable");
            const { code, stdout, stderr, reasonCode, approvalDecision } = result;
            if (stderr.length) process.stderr.write(stderr);
            if (code === 2) return { block: true, cancelled: reasonCode !== "approval_rejected" };
            if (hook.step === "$aw.permission" && approvalDecision !== "allow_once")
              return { block: true, cancelled: true };
            if (code !== 0) throw new AwError("deepseek_callback_failed");
            return parseDirective(stdout, hook, payload, replacementStep);
          },
        };
        sessions.set(sessionId, binding);
        if (!started.has(sessionId) && hooks.some(hook => hook.event === "session.start")) {
          started.add(sessionId);
          await observeSessionStart(binding, sessionId, { seam: "bridge/runTask" }, signal);
          signal?.throwIfAborted();
        }
        const result = await work();
        // Cordis can complete a cancelled tool with a local error result.
        signal?.throwIfAborted();
        return result;
      } finally {
        sessions.set(sessionId, null);
        admission.cancel();
        // ACP may finish its client request before the native callback drains.
        await Promise.allSettled(callbacks);
        try { await admission.closeAttached(); }
        finally { sessions.delete(sessionId); }
      }
    },
    close,
  };
  return bridge;
}
