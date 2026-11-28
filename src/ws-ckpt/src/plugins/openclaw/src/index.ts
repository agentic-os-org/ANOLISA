/**
 * ws-ckpt OpenClaw Plugin entry point.
 *
 * Exports {@link register} lifecycle function that the OpenClaw runtime
 * calls when loading the plugin via `register(api)`.
 *
 * The plugin registers:
 * - 7 tools: ws-ckpt-checkpoint, ws-ckpt-rollback,
 *   ws-ckpt-list, ws-ckpt-delete, ws-ckpt-diff, ws-ckpt-status, ws-ckpt-config
 * - 3 hooks: message_received, agent_end, session_start
 */

import { PluginConfigManager } from "./config.js";
import { EnvironmentChecker } from "./environment-check.js";
import { BtrfsManager, WorkspaceIndexUnavailableError } from "./btrfs-manager.js";
import type { PluginConfig } from "./types.js";
import { loadPersistedConfig } from "./persist.js";
import {
  definePluginEntry,
  type OpenClawPluginApi,
} from "../types-shim.js";
import { beginDefaultWorkspaceSetup, pluginState, cwdInsideWorkspace, cwdInsideWorkspaceReason } from "./state.js";
import { registerTools } from "./tool-registry.js";
import { registerHooks } from "./hooks.js";
import { ensureToolsAllowlist } from "./whitelist.js";
import { CrontabManager } from "./cron.js";

// ---------------------------------------------------------------------------
// register() — main entry point called by OpenClaw runtime
// ---------------------------------------------------------------------------

/**
 * Register the ws-ckpt plugin.
 *
 * Called by the OpenClaw runtime when the plugin is loaded. Performs
 * configuration loading, environment checks, workspace initialization,
 * and registers tools and hooks with the OpenClaw API.
 *
 * @param api - Plugin API provided by the OpenClaw runtime.
 */
function register(api: OpenClawPluginApi): void {
  pluginState.pluginApi = api;

  // ------------------------------------------------------------------
  // 1. Load and validate configuration
  // ------------------------------------------------------------------
  const configManager = new PluginConfigManager(loadPersistedConfig());
  const validation = configManager.validate();
  const previousWorkspace = pluginState.resolvedConfig?.workspace;
  const previousSchedules = pluginState.resolvedConfig?.cronSchedules ?? [];
  // Keep object identity stable across reloads so stale hook closures stay live.
  const fresh = configManager.getConfig();
  const config = pluginState.resolvedConfig
    ? Object.assign(pluginState.resolvedConfig, fresh)
    : (pluginState.resolvedConfig = fresh);

  const schedules = [...(config.cronSchedules ?? [])];
  const workspace = config.workspace;
  if (previousWorkspace !== undefined && (previousWorkspace !== workspace
      || previousSchedules.length !== schedules.length
      || schedules.some((schedule, index) => schedule !== previousSchedules[index]))) {
    // Reconcile a reload that discards an in-memory change after a failed save.
    // Any already queued writes must finish before this configuration takes effect in crontab.
    void CrontabManager.enqueueUpdate(
      () => CrontabManager.migrate(previousWorkspace, workspace, schedules),
    ).then((warnings) => {
      for (const warning of warnings) console.warn(`[ws-ckpt] ${warning}`);
    }).catch((error: unknown) => {
      console.warn("[ws-ckpt] Cron reload synchronization failed:", error);
    });
  }

  if (!validation.valid) {
    api.logger?.warn?.(
      `Configuration errors: ${validation.errors.join(", ")}`,
    );
  }

  // ------------------------------------------------------------------
  // 3. Create BtrfsManager (environment check deferred to async init)
  // ------------------------------------------------------------------
  // Idempotent: keep manager identity stable across reloads (config ref already shared).
  const manager = pluginState.manager ??= new BtrfsManager(config);
  manager.updateConfig(config);
  const isCurrentSetup = beginDefaultWorkspaceSetup();

  // Re-check environment on every register (daemon may start/stop between reloads).
  void (async () => {
    const checker = new EnvironmentChecker();
    const envResult = await checker.check();
    if (!isCurrentSetup()) return;
    pluginState.environmentReady = envResult.passed;

    if (!envResult.passed) {
      pluginState.defaultWorkspaceError = null;
      const missing: string[] = [];
      if (!envResult.cliAvailable) missing.push("ws-ckpt CLI not found");
      if (!envResult.daemonRunning) missing.push("daemon not running");
      console.warn(
        `[ws-ckpt] Degraded mode: ${missing.join(", ")}`,
      );
      return;
    }

    const cwdCheck = cwdInsideWorkspace(workspace);
    if (cwdCheck.inside) {
      pluginState.environmentReady = false;
      pluginState.defaultWorkspaceError = null;
      console.warn(`[ws-ckpt] Refusing: ${cwdInsideWorkspaceReason(cwdCheck.cwd, workspace)}`);
    } else {
      try {
        const ok = await manager.ensureWorkspace(workspace, isCurrentSetup);
        if (!isCurrentSetup()) return;
        pluginState.defaultWorkspaceError = null;
        if (!ok) {
          pluginState.environmentReady = false;
          console.warn(
            `[ws-ckpt] Degraded mode: workspace setup failed (${workspace})`,
          );
        }
      } catch (err) {
        if (!isCurrentSetup()) return;
        if (err instanceof WorkspaceIndexUnavailableError) {
          pluginState.defaultWorkspaceError = err.message;
        } else {
          pluginState.environmentReady = false;
          pluginState.defaultWorkspaceError = null;
        }
        console.warn(
          `[ws-ckpt] Degraded mode: workspace setup failed (${workspace}):`,
          err instanceof Error ? err.message : String(err),
        );
      }
    }

    // No register-time policy prefetch: the view tool queries daemon
    // every call anyway, and a stale prefetch from register time would
    // mislead the user/LLM if the policy changed since then. Aligns with
    // the hermes plugin (no cache).
  })();

  // ------------------------------------------------------------------
  // 4. Warn if ws-ckpt tools are missing from the active allowlist
  //    (entries are written at install time, never from register())
  // ------------------------------------------------------------------
  ensureToolsAllowlist(api);

  // ------------------------------------------------------------------
  // 5. Register tools
  // ------------------------------------------------------------------
  registerTools(api);

  // ------------------------------------------------------------------
  // 6. Register hooks
  // ------------------------------------------------------------------
  registerHooks(api, config);

  // ------------------------------------------------------------------
  // Done
  // ------------------------------------------------------------------
  // Registration complete — config available via ws-ckpt-config tool
}

// ---------------------------------------------------------------------------
// Plugin entry definition + exports
// ---------------------------------------------------------------------------

export default definePluginEntry({
  id: "ws-ckpt",
  name: "ws-ckpt",
  register,
});

export { register };

// Re-export components for external consumers
export { BtrfsManager } from "./btrfs-manager.js";
export { CommandExecutor } from "./commands.js";
export { CrontabManager } from "./cron.js";
export { SnapshotStore } from "./snapshot-store.js";
export { PluginConfigManager, DEFAULT_CONFIG } from "./config.js";
export { loadPersistedConfig, persistConfig } from "./persist.js";
export { EnvironmentChecker } from "./environment-check.js";
export type {
  PluginConfig,
  SnapshotInfo,
  CheckpointResult,
  RollbackResult,
  StatusReport,
  CleanupResult,
  CommandOutput,
} from "./types.js";
