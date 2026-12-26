/**
 * Tool handler functions for the ws-ckpt OpenClaw plugin.
 *
 * Each handle* function implements the business logic for one tool.
 * They access shared state via the pluginState singleton.
 */

import { CommandExecutor, extractTiming, NO_WORKSPACE_SPECIFIED_MSG } from "./commands.js";
import { checkpointResult, mapErrorToLLMMessage, type BtrfsManager } from "./btrfs-manager.js";
import type { AgentToolResult, OpenClawSessionContext } from "../types-shim.js";
import {
  pluginState, UNAVAILABLE_MSG, defaultWorkspaceError, cwdInsideWorkspace,
  cwdInsideWorkspaceReason, workspaceRegistrationPath, rememberRollback, beginWorkspaceSetup,
} from "./state.js";
import { parseWorkspaceCleanupJson, STALE_CRON_WARNING } from "./config.js";
import { persistConfig } from "./persist.js";
import { CrontabManager, parseSchedulesUpdate, type CronSyncDiagnostics } from "./cron.js";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

export function textToolResult(
  text: string,
  isError?: boolean,
): AgentToolResult {
  return {
    content: [{ type: "text", text }],
    details: isError ? { status: "failed" } : undefined,
  };
}

async function workspaceCwdError(
  selector: string,
  options?: { requireAbsolutePathOrId: boolean },
): Promise<string | undefined> {
  try {
    const workspace = await new CommandExecutor().resolveWorkspacePath(selector, options);
    const check = cwdInsideWorkspace(workspace);
    return check.inside ? cwdInsideWorkspaceReason(check.cwd, workspace) : undefined;
  } catch (error) {
    return error instanceof Error ? error.message : String(error);
  }
}

const WORKSPACE_UPDATE_BUSY = "Workspace setup is in progress. Retry the workspace update after it finishes.";
// Reserve config writes during validation without gating operations on the current binding.
let workspaceUpdateInProgress = false;

interface ReadBinding {
  manager: BtrfsManager;
  workspace: string;
  generation: number;
}

function captureReadBinding(): ReadBinding {
  const manager = pluginState.manager!;
  return {
    manager,
    workspace: pluginState.resolvedConfig!.workspace!,
    generation: manager.getWorkspaceGeneration(),
  };
}

function staleReadError(binding: ReadBinding, action: string): string | undefined {
  const readinessError = defaultWorkspaceError();
  if (readinessError) return readinessError;
  if (
    pluginState.manager !== binding.manager ||
    pluginState.resolvedConfig?.workspace !== binding.workspace ||
    binding.manager.getWorkspacePath() !== binding.workspace ||
    binding.manager.getWorkspaceGeneration() !== binding.generation
  ) {
    return `Workspace changed while ${action}. Retry with the intended workspace.`;
  }
  return undefined;
}

// ---------------------------------------------------------------------------
// Handler functions
// ---------------------------------------------------------------------------

export async function handleCheckpoint(
  argsStr?: string,
): Promise<{ text: string; isError: boolean }> {
  if (!pluginState.manager || !pluginState.environmentReady) {
    return { text: UNAVAILABLE_MSG, isError: true };
  }
  // pin is no longer exposed to plugin users (auto-cleanup disabled).
  const args = argsStr ? JSON.parse(argsStr) : {};
  const id = args.id;
  if (!id) {
    return { text: "Missing required parameter: id", isError: true };
  }
  const message = args.message?.trim() || "manual checkpoint";
  const explicitWs = (args.workspace as string | undefined)?.trim();

  // Explicit workspace bypasses the manager (and its workspace-bound cache),
  // mirroring the handleDelete pattern.
  if (explicitWs) {
    const cwdError = await workspaceCwdError(explicitWs);
    if (cwdError) return { text: cwdError, isError: true };
    try {
      const executor = new CommandExecutor();
      const output = await executor.checkpoint(explicitWs, id, { message });
      const result = checkpointResult(output, id);
      return { text: result.message, isError: !result.success };
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      return { text: `Checkpoint error: ${msg}`, isError: true };
    }
  }

  const ws = pluginState.resolvedConfig?.workspace;
  const readinessError = defaultWorkspaceError();
  if (readinessError || !ws) return { text: readinessError ?? "No workspace configured", isError: true };

  const cwdError = await workspaceCwdError(ws);
  if (cwdError) return { text: cwdError, isError: true };
  const workspaceError = defaultWorkspaceError();
  if (workspaceError) return { text: workspaceError, isError: true };
  if (pluginState.resolvedConfig?.workspace !== ws) {
    return { text: "Workspace changed while checking the working directory. Retry the checkpoint.", isError: true };
  }

  const result = await pluginState.manager.createCheckpoint({
    id,
    message,
  });
  if (result.skipped) {
    return { text: result.reason ?? result.message, isError: false };
  }
  return { text: result.message, isError: !result.success };
}

export async function handleRollback(
  target?: string,
  workspace?: string,
  numAncestors?: number,
  preview: boolean = false,
  context?: OpenClawSessionContext,
): Promise<{ text: string; isError: boolean }> {
  if (!pluginState.manager || !pluginState.environmentReady) {
    return { text: UNAVAILABLE_MSG, isError: true };
  }
  if (typeof preview !== "boolean") {
    return { text: "'preview' must be a boolean", isError: true };
  }
  const trimmed = target?.trim();

  if (trimmed && numAncestors !== undefined) {
    return { text: "'target' and 'numAncestors' are mutually exclusive", isError: true };
  }
  if (!trimmed && numAncestors === undefined) {
    return {
      text: "Either 'target' or 'numAncestors' is required.\n  target: snapshot id\n  numAncestors: number of ancestors to traverse (>=1)",
      isError: true,
    };
  }
  if (numAncestors !== undefined && (!Number.isInteger(numAncestors) || numAncestors < 1)) {
    return { text: "'numAncestors' must be an integer >= 1", isError: true };
  }

  const explicitWs = workspace?.trim();
  const resolvedWs = explicitWs || pluginState.resolvedConfig?.workspace;
  if (!resolvedWs) {
    return { text: "No workspace configured", isError: true };
  }
  if (!explicitWs) {
    const workspaceError = defaultWorkspaceError();
    if (workspaceError) return { text: workspaceError, isError: true };
  }

  const rollbackManager = pluginState.manager;
  let registration: string | undefined;
  if (!preview) {
    let registrationPath: string;
    try {
      registrationPath = await new CommandExecutor().resolveWorkspacePath(resolvedWs);
    } catch (error) {
      return { text: error instanceof Error ? error.message : String(error), isError: true };
    }
    if (!explicitWs) {
      const workspaceError = defaultWorkspaceError();
      if (workspaceError) return { text: workspaceError, isError: true };
      if (pluginState.manager !== rollbackManager || rollbackManager.getWorkspacePath() !== resolvedWs) {
        return { text: "Workspace changed while resolving rollback. Retry with the intended workspace.", isError: true };
      }
    }
    const cwdCheck = cwdInsideWorkspace(registrationPath);
    if (cwdCheck.inside) {
      return { text: cwdInsideWorkspaceReason(cwdCheck.cwd, registrationPath), isError: true };
    }
    registration = workspaceRegistrationPath(registrationPath);
  }
  if (explicitWs) {
    const execResult = await runRollbackViaExecutor(resolvedWs, trimmed || undefined, numAncestors, preview);
    if (!execResult.isError && registration !== undefined) {
      rememberRollback(registration, context);
    }
    return execResult;
  }

  const result = await rollbackManager.rollback(trimmed || undefined, numAncestors, preview);
  if (result.success && registration !== undefined) {
    rememberRollback(registration, context);
  }
  return { text: result.message, isError: !result.success };
}

async function runRollbackViaExecutor(
  ws: string,
  target?: string,
  numAncestors?: number,
  preview: boolean = false,
): Promise<{ text: string; isError: boolean }> {
  try {
    const executor = new CommandExecutor();
    const output = await executor.rollback(ws, target, numAncestors, preview);
    if (output.exitCode !== 0) {
      const label = target || `ancestors=${numAncestors}`;
      return { text: mapErrorToLLMMessage(output.stderr, { id: label }), isError: true };
    }
    if (preview) {
      return {
        text: output.stdout.replace(/\x1b\[[0-9;]*m/g, "").trim(),
        isError: false,
      };
    }
    const timing = extractTiming(output.stdout);
    const desc = target ? `Rolled back to ${target}` : `Rolled back ${numAncestors} ancestor(s)`;
    return { text: `${desc}${timing}`, isError: false };
  } catch (error) {
    const msg = error instanceof Error ? error.message : String(error);
    return { text: `Rollback error: ${msg}`, isError: true };
  }
}

export async function handleListCheckpoints(): Promise<{
  text: string;
  isError: boolean;
}> {
  const workspaceError = defaultWorkspaceError();
  if (workspaceError) {
    return { text: workspaceError, isError: true };
  }
  const binding = captureReadBinding();
  try {
    const store = binding.manager.getStore();
    const deletions = store.deletionCount;
    const checkpoints = await binding.manager.listCheckpoints();
    const staleError = staleReadError(binding, "listing checkpoints");
    if (staleError) {
      return { text: staleError, isError: true };
    }
    if (deletions !== store.deletionCount) {
      return { text: "Checkpoint deleted while listing. Retry to get the current list.", isError: true };
    }
    if (checkpoints.length === 0) {
      return {
        text: "No checkpoints found. The workspace is active and daemon is responding — there are simply no snapshots yet.",
        isError: false,
      };
    }
    const flag = (value?: boolean) => value === undefined ? "?" : value ? "yes" : "no";
    const header = ["ID", "Created At", "Missing", "Pinned", "Message", "Metadata", "Detail"];
    const rows = checkpoints.map((cp) => [
      cp.snapshot,
      cp.createdAt,
      flag(cp.missing),
      flag(cp.pinned),
      cp.message ?? "",
      cp.metadata ? JSON.stringify(cp.metadata) : "",
      cp.detail === "summary"
        ? `summary (omitted: ${(cp.omittedFields ?? []).join(", ") || "details"})`
        : "full",
    ]);
    // The CLI aggregates pages. Spreading every row into Math.max can
    // exceed the runtime's argument limit. Bound only alignment padding:
    // padEnd preserves longer values without expanding every other row.
    const maxAlignmentWidth = 96;
    const widths = header.map((h) => h.length);
    for (const row of rows) {
      for (let i = 0; i < row.length; i++) {
        widths[i] = Math.max(widths[i], Math.min(row[i].length, maxAlignmentWidth));
      }
    }
    const fmt = (cols: string[]) =>
      cols.map((c, i) => c.padEnd(widths[i])).join("  ");
    const lines: string[] = [
      `Checkpoints (${checkpoints.length}):`,
      "",
      fmt(header),
      widths.map((w) => "-".repeat(w)).join("  "),
    ];
    for (const row of rows) lines.push(fmt(row));
    return { text: lines.join("\n"), isError: false };
  } catch (error) {
    const staleError = staleReadError(binding, "listing checkpoints");
    if (staleError) {
      return { text: staleError, isError: true };
    }
    const message = error instanceof Error ? error.message : String(error);
    return { text: `List checkpoints error: ${message}`, isError: true };
  }
}

export async function handleDelete(
  snapshot?: string,
  workspace?: string,
): Promise<{ text: string; isError: boolean }> {
  const manager = pluginState.manager;
  if (!manager || !pluginState.environmentReady) {
    return { text: UNAVAILABLE_MSG, isError: true };
  }
  if (!snapshot) {
    return {
      text: "Usage: ws-ckpt-delete <snapshot> [workspace]\n  snapshot: snapshot ID to delete (required)\n  workspace: workspace path (optional, defaults to current)",
      isError: true,
    };
  }
  const ws = workspace || pluginState.resolvedConfig?.workspace;
  if (!ws) {
    return { text: "No workspace path available", isError: true };
  }
  if (!workspace) {
    const workspaceError = defaultWorkspaceError();
    if (workspaceError) return { text: workspaceError, isError: true };
  }
  try {
    const executor = new CommandExecutor();
    const activeWorkspace = manager.getWorkspacePath();
    const output = await executor.delete(snapshot, { workspace: ws, force: true });
    if (output.exitCode !== 0) {
      return { text: mapErrorToLLMMessage(output.stderr, { id: snapshot }), isError: true };
    }
    if (activeWorkspace && manager === pluginState.manager && activeWorkspace === manager.getWorkspacePath()) {
      try {
        // The daemon resolves both IDs and aliases of registered workspace paths.
        let matches = ws === activeWorkspace;
        if (!matches) {
          const [deletedId, activeId] = await Promise.all([
            getWorkspaceRegistrationId(executor, ws),
            getWorkspaceRegistrationId(executor, activeWorkspace),
          ]);
          matches = deletedId === activeId;
        }
        if (
          matches && manager === pluginState.manager && activeWorkspace === manager.getWorkspacePath()
        ) {
          manager.getStore().remove(snapshot);
        }
      } catch (error) {
        const msg = error instanceof Error ? error.message : String(error);
        console.warn(`[ws-ckpt] Snapshot deleted but cache update failed: ${msg}`);
      }
    }
    return { text: `Snapshot ${snapshot} deleted${extractTiming(output.stdout)}`, isError: false };
  } catch (error) {
    const msg = error instanceof Error ? error.message : String(error);
    return { text: `Delete error: ${msg}`, isError: true };
  }
}

async function getWorkspaceRegistrationId(executor: CommandExecutor, workspace: string): Promise<string> {
  const output = await executor.status(workspace, "json");
  if (output.exitCode !== 0) throw new Error(output.stderr || output.stdout);
  const report = JSON.parse(output.stdout) as { workspaces?: { ws_id?: unknown }[] } | null;
  const entries = report?.workspaces;
  const id = Array.isArray(entries) && entries.length === 1 ? entries[0]?.ws_id : undefined;
  if (typeof id !== "string" || !id) {
    throw new Error(`Expected one registered workspace ID for ${JSON.stringify(workspace)}`);
  }
  return id;
}

export async function handleDiff(
  fromArg?: string,
  toArg?: string,
): Promise<{ text: string; isError: boolean }> {
  if (!pluginState.manager || !pluginState.environmentReady) {
    return { text: UNAVAILABLE_MSG, isError: true };
  }
  if (!fromArg) {
    return {
      text: "Usage: ws-ckpt-diff <from> [<to>]\n  from: source snapshot id\n  to:   target snapshot id",
      isError: true,
    };
  }
  const workspaceError = defaultWorkspaceError();
  if (workspaceError) {
    return { text: workspaceError, isError: true };
  }
  const binding = captureReadBinding();
  const result = await binding.manager.execDiffRaw(fromArg, toArg);
  const staleError = staleReadError(binding, "running diff");
  if (staleError) {
    return { text: staleError, isError: true };
  }
  return { text: result.text, isError: !result.success };
}

export async function handleStatus(): Promise<{ text: string; isError: boolean }> {
  const workspaceError = defaultWorkspaceError();
  if (workspaceError) {
    return { text: workspaceError, isError: true };
  }
  const binding = captureReadBinding();
  const result = await binding.manager.getStatus();
  const staleError = staleReadError(binding, "checking status");
  if (staleError) {
    return { text: staleError, isError: true };
  }
  const statusText = result.success
    ? `${result.message}\n(This is the complete daemon status report.)`
    : result.message;
  return { text: statusText, isError: !result.success };
}

export async function handleConfig(
  action?: string,
  key?: string,
  value?: string,
): Promise<{ text: string; isError: boolean }> {
  if (!pluginState.resolvedConfig) {
    return { text: UNAVAILABLE_MSG, isError: true };
  }

  const act = (action ?? "view").toLowerCase();

  if (act === "view") {
    const cfg = pluginState.resolvedConfig;
    const lines: string[] = ["Current ws-ckpt configuration:\n"];
    lines.push(`  autoCheckpoint: ${cfg.autoCheckpoint}`);

    // A missing workspace is a usage error, not a connectivity failure:
    // cmd.config() would synthesize the refusal without ever querying the
    // daemon. Short-circuit here (mirrors hermes's _require_workspace
    // pre-check) and quote the same guidance the CLI path surfaces, so
    // operators fix the workspace config instead of troubleshooting daemon
    // reachability.
    if (!cfg.workspace) {
      lines.push(`  maxSnapshotsNum: (unknown — no workspace configured)`);
      lines.push(`  maxSnapshotsDuration: (unknown — no workspace configured)`);
      lines.push(`  workspace: (not set)`);
      lines.push(`\n(${NO_WORKSPACE_SPECIFIED_MSG})`);
      return { text: lines.join("\n"), isError: false };
    }

    // Always query daemon via `--format json` (stable versioned wire shape;
    // text format isn't a contract). No module-level cache — render
    // directly from this call's parsed result. Aligns with hermes plugin
    // and removes by construction the cross-call RMW race the old cache
    // had. Daemon unreachable / parse-error are reported explicitly; we
    // NEVER fall back to a potentially-stale "last-known" value without
    // saying so, and NEVER silently degrade either to "disabled" (that
    // conflation was the original openclaw bug).
    const cmd = new CommandExecutor();
    const cfgResult = await cmd.config();
    if (cfgResult.exitCode !== 0) {
      lines.push(`  maxSnapshotsNum: (daemon unreachable)`);
      lines.push(`  maxSnapshotsDuration: (daemon unreachable)`);
      lines.push(`  workspace: ${cfg.workspace}`);
      const daemonError = cfgResult.stderr.trim()
        ? mapErrorToLLMMessage(cfgResult.stderr)
        : "no output";
      lines.push(`\n(could not query daemon: ${daemonError})`);
      return { text: lines.join("\n"), isError: false };
    }
    const parsed = parseWorkspaceCleanupJson(cfgResult.stdout);
    switch (parsed.kind) {
      case "parse-error":
        lines.push(`  maxSnapshotsNum: (unknown — daemon response unparseable)`);
        lines.push(`  maxSnapshotsDuration: (unknown — daemon response unparseable)`);
        break;
      case "disabled":
        lines.push(`  maxSnapshotsNum: not set - auto-cleanup disabled`);
        lines.push(`  maxSnapshotsDuration: not set - auto-cleanup disabled`);
        break;
      case "count":
        lines.push(`  maxSnapshotsNum: ${parsed.num}`);
        lines.push(`  maxSnapshotsDuration: not set`);
        break;
      case "age":
        lines.push(`  maxSnapshotsNum: not set`);
        lines.push(`  maxSnapshotsDuration: ${parsed.duration}`);
        break;
    }
    lines.push(`  workspace: ${cfg.workspace}`);
    const schedules = cfg.cronSchedules ?? [];
    if (schedules.length > 0) {
      lines.push("  cronSchedules:");
      for (const expr of schedules) lines.push(`    - ${expr}`);
    } else {
      lines.push("  cronSchedules:  (disabled)");
    }
    lines.push("\nNote: maxSnapshotsNum / maxSnapshotsDuration are this workspace's effective auto-cleanup policy (per-ws override on top of the daemon default).");
    if (parsed.kind === "parse-error") {
      lines.push(`\n(daemon response did not match expected schema: ${parsed.reason})`);
    }
    return { text: lines.join("\n"), isError: false };
  }

  if (act === "update" || act === "set") {
    if (!key) {
      return {
        text: "Usage: ws-ckpt-config update <key> <value>\n  Available keys: autoCheckpoint, cronSchedules, maxSnapshotsNum, maxSnapshotsDuration, workspace",
        isError: true,
      };
    }

    // Workspace resolution + per-ws scoping live in `cmd.config()`: it falls
    // back to `pluginState.resolvedConfig.workspace`, refuses (exit 2) if
    // neither is set, and reports the chosen ws via `usedWorkspace`.

    if (key === "maxSnapshotsNum") {
      if (value === undefined || value.trim() === "") {
        return { text: "maxSnapshotsNum requires a value (positive integer, or \"unset\" to restore inherit-global)", isError: true };
      }

      // unset = restore default (delete policy.toml) so admin's later global toggle wins.
      if (value.trim() === "unset") {
        const cmd = new CommandExecutor();
        const result = await cmd.config(undefined, { reset: true });
        if (result.exitCode !== 0) {
          return { text: `Failed to reset workspace policy: ${mapErrorToLLMMessage(result.stderr)}`, isError: true };
        }
        return { text: `Cleared: maxSnapshotsNum unset — workspace ${result.usedWorkspace} now inherits global auto-cleanup.`, isError: false };
      }

      // --- set path ---
      // parseInt("20abc") returns 20 (silent truncation); reject anything that
      // isn't a clean positive-integer literal so we match hermes's int(value).
      const trimmed = value.trim();
      if (!/^[1-9]\d*$/.test(trimmed)) {
        return { text: "maxSnapshotsNum must be a positive integer", isError: true };
      }
      const num = Number(trimmed);
      const cmd = new CommandExecutor();
      const result = await cmd.config(undefined, { enableAutoCleanup: true, autoCleanupKeep: String(num) });
      if (result.exitCode !== 0) {
        return { text: `Failed to configure workspace: ${mapErrorToLLMMessage(result.stderr)}`, isError: true };
      }
      return { text: `Updated workspace policy for ${result.usedWorkspace}: maxSnapshotsNum = ${num} (auto-cleanup enabled, keep ${num})`, isError: false };
    }

    if (key === "maxSnapshotsDuration") {
      if (value === undefined || String(value).trim() === "") {
        return { text: "maxSnapshotsDuration requires a value (e.g. \"7d\", \"24h\", or \"unset\" to restore inherit-global)", isError: true };
      }

      const duration = String(value).trim();

      // unset = restore default (delete policy.toml) so admin's later global toggle wins.
      if (duration === "unset") {
        const cmd = new CommandExecutor();
        const result = await cmd.config(undefined, { reset: true });
        if (result.exitCode !== 0) {
          return { text: `Failed to reset workspace policy: ${mapErrorToLLMMessage(result.stderr)}`, isError: true };
        }
        return { text: `Cleared: maxSnapshotsDuration unset — workspace ${result.usedWorkspace} now inherits global auto-cleanup.`, isError: false };
      }

      // The CLI interprets a unitless integer as a snapshot count.
      if (/^\+?[0-9]+$/.test(duration)) {
        return {
          text: "maxSnapshotsDuration requires a duration unit (s/m/h/d/w), e.g. 7d. Use maxSnapshotsNum for a snapshot count.",
          isError: true,
        };
      }

      const cmd = new CommandExecutor();
      const result = await cmd.config(undefined, { enableAutoCleanup: true, autoCleanupKeep: duration });
      if (result.exitCode !== 0) {
        return { text: `Failed to configure workspace: ${mapErrorToLLMMessage(result.stderr)}`, isError: true };
      }
      return { text: `Updated workspace policy for ${result.usedWorkspace}: maxSnapshotsDuration = ${duration} (auto-cleanup enabled, keep ${duration})`, isError: false };
    }

    if (key === "autoCheckpoint") {
      if (value === undefined) {
        return { text: 'autoCheckpoint requires a value: "true" or "false"', isError: true };
      }
      const normalized = value.trim().toLowerCase();
      // LLM tool callers and shell users emit a wide vocabulary; accept the
      // common bool aliases instead of failing silently for anyone who didn't
      // read stderr. Canonical form remains "true"/"false" in tool descriptions.
      let coerced: boolean;
      if (["true", "1", "yes", "on", "enabled"].includes(normalized)) {
        coerced = true;
      } else if (["false", "0", "no", "off", "disabled"].includes(normalized)) {
        coerced = false;
      } else {
        return { text: `autoCheckpoint must be "true" or "false" (got "${value}")`, isError: true };
      }
      if (coerced) {
        const revision = pluginState.autoCheckpointConfigRevision;
        const ws = pluginState.resolvedConfig.workspace;
        if (ws) {
          const cwdError = await workspaceCwdError(ws);
          if (cwdError) return { text: cwdError, isError: true };
          if (pluginState.autoCheckpointConfigRevision !== revision) {
            return { text: "autoCheckpoint changed during validation. Retry the config update.", isError: true };
          }
          if (pluginState.resolvedConfig.workspace !== ws) {
            return { text: "Workspace changed while checking the working directory. Retry the config update.", isError: true };
          }
        }
      }
      pluginState.autoCheckpointConfigRevision++;
      pluginState.resolvedConfig.autoCheckpoint = coerced;
      const persistErr = persistConfig({ autoCheckpoint: coerced });
      const persistNote = persistErr
        ? `\n\nWARNING: Failed to persist config: ${persistErr}. Change is in-memory only.`
        : "";
      return {
        text: `Config updated: autoCheckpoint = ${coerced}${persistNote}`,
        isError: false,
      };
    }

    if (key === "workspace") {
      if (!value) {
        return { text: "workspace requires a path or registered workspace ID", isError: true };
      }
      if (/[\n\r]/.test(value)) {
        // The workspace path is interpolated into crontab lines; a line
        // break would install everything after it as an independent cron
        // entry (see cron.ts buildCronLine).
        return { text: "workspace must be a single-line path or registered workspace ID", isError: true };
      }
      if (workspaceUpdateInProgress || pluginState.workspaceSetup) {
        return { text: WORKSPACE_UPDATE_BUSY, isError: true };
      }
      workspaceUpdateInProgress = true;
      let finishSetup: (() => void) | undefined;
      try {
        // Validate the target before taking ownership of the manager binding.
        const cwdError = await workspaceCwdError(value, { requireAbsolutePathOrId: true });
        if (cwdError) return { text: cwdError, isError: true };
        if (pluginState.workspaceSetup) return { text: WORKSPACE_UPDATE_BUSY, isError: true };

        finishSetup = beginWorkspaceSetup("config");
        const oldWs = pluginState.resolvedConfig.workspace;
        pluginState.resolvedConfig.workspace = value;
        // Registration may still have an in-flight status or init for oldWs.
        // Let it finish before changing the manager binding.
        if (pluginState.registrationSetup) await pluginState.registrationSetup.done;
        const schedules = pluginState.resolvedConfig.cronSchedules ?? [];
        const warnings = await CrontabManager.migrate(oldWs, value, schedules);
        const persistErr = persistConfig({ workspace: value });
        let setupFailed = false;
        let setupDetail = "";
        if (pluginState.manager) {
          try {
            setupFailed = !(await pluginState.manager.ensureWorkspace(value));
            if (!setupFailed) pluginState.environmentReady = true;
          } catch (error) {
            setupFailed = true;
            setupDetail = `: ${error instanceof Error ? error.message : String(error)}`;
          }
        }
        let msg = `Config updated: workspace = ${value}`;
        if (persistErr) msg += `\n\nWARNING: Failed to persist config: ${persistErr}. Change is in-memory only.`;
        if (setupFailed) {
          msg += `\n\nWARNING: workspace setup failed for ${value}${setupDetail}. ` +
            "Default checkpoint and rollback (including preview) and automatic session checkpoints are paused. " +
            "Check the daemon and workspace, then retry the same configuration from a session outside that directory.";
        }
        if (warnings.length > 0) msg += "\n\n" + warnings.join("\n");
        return { text: msg, isError: false };
      } finally {
        finishSetup?.();
        workspaceUpdateInProgress = false;
      }
    }

    if (key === "cronSchedules") {
      if (value === undefined) {
        return {
          text: 'cronSchedules requires a value. Use: add "EXPR", remove "EXPR", or set \'["EXPR"]\'',
          isError: true,
        };
      }
      const ws = pluginState.resolvedConfig.workspace;
      if (!ws) {
        return { text: "No workspace configured", isError: true };
      }
      const current = [...(pluginState.resolvedConfig.cronSchedules ?? [])];
      const parsed = parseSchedulesUpdate(value, current);
      if ("error" in parsed) {
        return { text: parsed.error, isError: true };
      }
      pluginState.resolvedConfig.cronSchedules = parsed.schedules;
      const persistErr = persistConfig({ cronSchedules: parsed.schedules });
      let warnings = "";
      if (persistErr) {
        warnings += `\n\nWARNING: Failed to persist config: ${persistErr}. Change is in-memory only.`;
      }
      const diagnostics: CronSyncDiagnostics = {};
      if (!(await CrontabManager.syncWithRetry(ws, parsed.schedules, undefined, { diagnostics }))) {
        const reason = diagnostics.lockError
          ? `due to cron lock failure: ${diagnostics.lockError.message}`
          : "after 3 attempts.";
        warnings += `\n\nWARNING: Failed to sync crontab ${reason} ${STALE_CRON_WARNING}`;
        if (parsed.schedules.length === 0) {
          warnings += " Session start does not retry removal when no schedules are configured.";
        } else if (!diagnostics.lockError) {
          warnings += " Apply the new schedules with a manual retry.";
        }
      }
      return {
        text: `cronSchedules updated: ${parsed.schedules.length > 0 ? JSON.stringify(parsed.schedules) : "(disabled)"}` + warnings,
        isError: false,
      };
    }

    return {
      text: `Unknown config key: ${key}. Available: autoCheckpoint, cronSchedules, maxSnapshotsNum, maxSnapshotsDuration, workspace`,
      isError: true,
    };
  }

  return {
    text: `Unknown action: ${act}. Use "view" or "update".`,
    isError: true,
  };
}
