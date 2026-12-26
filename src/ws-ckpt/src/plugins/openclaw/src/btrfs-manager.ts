/**
 * Core manager for the ws-ckpt plugin.
 *
 * Orchestrates workspace initialization, checkpoint creation, rollback,
 * listing, diff, status queries, and cleanup by delegating to the
 * {@link CommandExecutor} and maintaining a local {@link SnapshotStore} cache.
 */

import { CommandExecutor, extractTiming, isWorkspacePathSelector } from "./commands.js";
import { SnapshotStore, sortNewestFirst } from "./snapshot-store.js";
import type {
  CheckpointResult,
  CommandOutput,
  CleanupResult,
  PluginConfig,
  RollbackResult,
  SnapshotInfo,
  StatusReport,
} from "./types.js";

function extractSnapshotNotFoundId(diagnostic: string): string | null {
  const match = diagnostic.match(/snapshot not found(?: in [^:\r\n]*)?: ([^\r\n]*)/i);
  return match ? match[1] : null;
}

function isSnapshotNotFoundMessage(diagnostic: string): boolean {
  return /snapshot not found\b/i.test(diagnostic) || /:\s*not found\s*$/i.test(diagnostic);
}

/**
 * Map CLI stderr to LLM-friendly error messages.
 * These messages are designed to be understood by AI agents.
 */
export function mapErrorToLLMMessage(stderr: string, context?: { id?: string }): string {
  const diagnostic = stderr.replace(/\x1b\[[0-9;]*m/g, '').trim();
  const lowered = diagnostic.toLowerCase();

  // A filename may itself contain words such as "active write" or "not found".
  if (lowered.includes('cannot be represented as utf-8')) {
    return 'A workspace path cannot be represented as UTF-8. ' +
      'This is NOT retryable until the filename is fixed. ' +
      'Use a valid UTF-8 name for the affected file or directory. ' +
      'The operation and escaped path token are shown in this diagnostic:\n' + diagnostic;
  }
  // Typed or structured NotFound errors take priority over generic substring
  // heuristics: snapshot IDs and workspace paths may contain words like
  // "active write", "already exists", "snapshot", or " timeout ". A typed
  // WorkspaceNotFound wins over untyped snapshot patterns because the path
  // itself may contain "snapshot not found: ...".
  if (lowered.includes('[workspacenotfound]')) {
    return 'Workspace not found. Use ws-ckpt-init to initialize first.';
  }
  const snapshotNotFoundId = extractSnapshotNotFoundId(diagnostic);
  if (lowered.includes('[snapshotnotfound]')) {
    if (snapshotNotFoundId !== null || isSnapshotNotFoundMessage(diagnostic)) {
      const snapshotId = snapshotNotFoundId || context?.id || 'unknown';
      return `Snapshot '${snapshotId}' not found. Use ws-ckpt-list to view available snapshots.`;
    }
    // Other typed SnapshotNotFound variants (ambiguous prefix, missing
    // subvolume, multiple workspaces, broken lineage) keep their actionable
    // diagnostic instead of collapsing to a generic not-found message.
    return diagnostic;
  }
  if (snapshotNotFoundId !== null) {
    return `Snapshot '${snapshotNotFoundId}' not found. Use ws-ckpt-list to view available snapshots.`;
  }
  if (/workspace not found:/i.test(diagnostic)) {
    return 'Workspace not found. Use ws-ckpt-init to initialize first.';
  }
  if (lowered.includes('already exists')) {
    return `Snapshot ID '${context?.id ?? 'unknown'}' already exists in this workspace. Use a different ID.`;
  }
  if (lowered.includes('active write') || lowered.includes('write operations')) {
    return 'Workspace has active write operations. Wait a moment and retry.';
  }
  if (lowered.includes('insufficient')) {
    return 'Insufficient disk space for snapshot. Delete old snapshots to free space.';
  }
  // daemon flattens anyhow chains via `format!("{:#}", e)`, so inner io errors leak generic substrings.
  if (lowered.includes('cwd scan failed')) {
    return 'ws-ckpt could not scan /proc to verify workspace occupants ' +
      '(typically a transient /proc/canonicalize race). ' +
      'This is retryable — wait a moment and try again.';
  }
  if (lowered.includes('have cwd inside workspace')) {
    return 'Other processes have their working directory inside the workspace. ' +
      'ws-ckpt cannot proceed because the symlink swap would break those processes. ' +
      'This is NOT retryable. The user must move affected processes out of the workspace.';
  }
  if (lowered.includes('daemon is not running') || lowered.includes('daemon is starting up')) {
    return 'ws-ckpt daemon is not responding. Is it running?';
  }
  if (lowered.includes('not found') && lowered.includes('snapshot')) {
    return `Snapshot '${context?.id ?? 'unknown'}' not found. Use ws-ckpt-list to view available snapshots.`;
  }
  if (lowered.includes('not found') && lowered.includes('workspace')) {
    return 'Workspace not found. Use ws-ckpt-init to initialize first.';
  }
  // Default: return original stderr cleaned of ANSI codes
  return diagnostic;
}

/** Even on exit 1 or 2 the CLI writes its checkpoint verdict to stdout. */
export function checkpointResult(output: CommandOutput, id: string): CheckpointResult {
  let reply: Record<string, unknown> | undefined;
  try {
    reply = JSON.parse(output.stdout);
  } catch {
    // A spawn error or signal may leave no JSON. Keep the process diagnostic.
  }
  const unknown = "Checkpoint outcome unknown. The snapshot may exist. Check ws-ckpt list before retrying.";
  if (reply?.schema === "ws-ckpt.checkpoint.v1") {
    const { status, created, snapshot_id, reason, code, message, elapsed_secs } = reply;
    if (status === "unknown" && created === null) {
      return { success: false, message: unknown };
    }
    if (status === "known_no_effect" && created === false &&
        typeof code === "string" && typeof message === "string") {
      return { success: false, message: mapErrorToLLMMessage("Error [" + code + "]: " + message, { id }) };
    }
    if (output.exitCode === 0) {
      if (status === "succeeded" && created === true && snapshot_id === id) {
        const timing = typeof elapsed_secs === "number" && Number.isFinite(elapsed_secs)
          ? " (Completed in " + elapsed_secs.toFixed(3) + "s)" : "";
        return { success: true, snapshot: id, message: "Checkpoint created: " + id + timing };
      }
      if (status === "skipped" && created === false && typeof reason === "string") {
        return { success: true, skipped: true, reason, message: reason };
      }
    }
  }
  return { success: false, message: output.stderr ? mapErrorToLLMMessage(output.stderr, { id }) : unknown };
}

/**
 * BtrfsManager is the high-level API consumed by the plugin entry point.
 *
 * It tracks message / step counters internally so callers (hooks, tools)
 * do not need to manage sequencing themselves.
 */
export class BtrfsManager {
  private executor: CommandExecutor;
  private store: SnapshotStore;
  private config: PluginConfig;

  /** Current workspace path (set during {@link initialize}). */
  private workspacePath: string | null = null;
  private targetWorkspacePath: string | null = null;
  private workspaceGeneration = 0;
  private setupAttempt = 0;
  private cacheRevision = 0;

  /**
   * Create a new BtrfsManager.
   *
   * @param config - Resolved plugin configuration.
   */
  constructor(config: PluginConfig) {
    this.config = config;
    this.executor = new CommandExecutor();
    this.store = new SnapshotStore();
  }

  // -----------------------------------------------------------------------
  // Lifecycle
  // -----------------------------------------------------------------------

  /**
   * Ensure the workspace is initialized.
   *
   * Checks whether the workspace is already managed by ws-ckpt
   * (via `ws-ckpt status`) before falling back to path-based `ws-ckpt init`.
   *
   * @param workspacePath - Workspace directory path or registered workspace ID.
   * @returns `true` if the workspace is ready, `false` otherwise.
   */
  public async ensureWorkspace(workspacePath: string): Promise<boolean> {
    return this.setupWorkspace(workspacePath, true);
  }

  public updateConfig(config: PluginConfig): void {
    this.config = config;
  }
  
  /**
   *
   * This must be called before any other operation. If the workspace is
   * already managed by ws-ckpt, the init command is idempotent.
   *
   * @param workspacePath - Absolute path to the workspace directory.
   * @returns `true` if initialization succeeded, `false` otherwise.
   */
  public async initialize(workspacePath: string): Promise<boolean> {
    return this.setupWorkspace(workspacePath, false);
  }

  // -----------------------------------------------------------------------
  // Checkpoint / Rollback / List (exposed as tools)
  // -----------------------------------------------------------------------

  /**
   * Create a checkpoint of the current workspace state.
   *
   * The daemon assigns a hash-based snapshot ID and returns it in
   * `CheckpointOk { snapshot_id }`. The plugin forwards message
   * and metadata.
   *
   * @param options - Checkpoint options: message, metadata JSON string.
   * @returns A {@link CheckpointResult} describing the outcome.
   */
  public async createCheckpoint(options?: {
    id?: string;
    message?: string;
    metadata?: string;
  }): Promise<CheckpointResult> {
    if (!this.workspacePath) {
      return { success: false, message: "Workspace not initialized" };
    }

    const snapshotId = options?.id ?? `snap-${Date.now()}`;
    const generation = this.workspaceGeneration;
    try {
      const output = await this.executor.checkpoint(
        this.workspacePath,
        snapshotId,
        {
          message: options?.message,
          metadata: options?.metadata,
        },
      );

      const result = checkpointResult(output, snapshotId);
      if (!result.success || result.skipped) return result;

      // Update local cache
      let parsedMetadata: Record<string, unknown> | undefined;
      if (options?.metadata) {
        try { parsedMetadata = JSON.parse(options.metadata); } catch { /* ignore */ }
      }
      const info: SnapshotInfo = {
        snapshot: snapshotId,
        message: options?.message,
        metadata: parsedMetadata,
        createdAt: new Date().toISOString(),
      };
      if (generation === this.workspaceGeneration) {
        this.store.add(info);
        ++this.cacheRevision;
      }

      return result;
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      return { success: false, message: `Checkpoint error: ${msg}` };
    }
  }

  /**
   * Roll back the workspace to a specified checkpoint or N ancestors back.
   *
   * @param target       - Snapshot identifier (mutually exclusive with numAncestors).
   * @param numAncestors - Number of ancestors to traverse (mutually exclusive with target).
   * @param preview      - Show changes without executing the rollback.
   * @returns A {@link RollbackResult} describing the outcome.
   */
  public async rollback(
    target?: string,
    numAncestors?: number,
    preview: boolean = false,
  ): Promise<RollbackResult> {
    if (!this.workspacePath) {
      return { success: false, message: "Workspace not initialized" };
    }

    const label = target || `ancestors=${numAncestors}`;
    const workspacePath = this.workspacePath;
    const generation = this.workspaceGeneration;
    try {
      const output = await this.executor.rollback(
        workspacePath,
        target,
        numAncestors,
        preview,
      );

      if (output.exitCode !== 0) {
        return {
          success: false,
          target,
          message: mapErrorToLLMMessage(output.stderr, { id: label }),
        };
      }

      if (preview) {
        return {
          success: true,
          target,
          message: output.stdout.replace(/\x1b\[[0-9;]*m/g, "").trim(),
        };
      }

      // Rollback changes the workspace state; refresh snapshot cache from daemon
      await this.refreshSnapshotCache(workspacePath, generation);

      const desc = target ? `Rolled back to ${target}` : `Rolled back ${numAncestors} ancestor(s)`;
      return { success: true, target, message: `${desc}${extractTiming(output.stdout)}` };
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      return { success: false, target, message: `Rollback error: ${msg}` };
    }
  }

  /**
   * List all checkpoints for the current workspace.
   *
   * @returns An array of {@link SnapshotInfo} objects.
   */
  public async listCheckpoints(): Promise<SnapshotInfo[]> {
    if (!this.workspacePath) {
      return [];
    }

    const generation = this.workspaceGeneration;
    const cacheRevision = this.cacheRevision;
    try {
      const output = await this.executor.list(this.workspacePath, "json");
      if (generation !== this.workspaceGeneration) {
        throw new Error("Workspace changed while listing checkpoints. Retry with the intended workspace.");
      }

      if (output.exitCode !== 0) {
        throw new Error(
          `Failed to list checkpoints: ${mapErrorToLLMMessage(output.stderr)}`,
        );
      }

      const parsed = this.parseSnapshotList(output.stdout);
      if (cacheRevision === this.cacheRevision) {
        this.replaceSnapshotCache(parsed);
        return this.store.getAll();
      }
      // A newer cache update won; leave it alone, but answer in the order
      // the cached path uses so parallel lists of the same rows match.
      return sortNewestFirst(parsed);
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      console.error(`[ws-ckpt] List error: ${message}`);
      if (message.startsWith("Failed to list checkpoints:")) {
        throw error;
      }
      throw new Error(`Failed to list checkpoints: ${message}`);
    }
  }

  // -----------------------------------------------------------------------
  // Phase 2 extensions
  // -----------------------------------------------------------------------

  /**
   * Execute diff and return the raw CLI output without parsing.
   */
  public async execDiffRaw(from: string, to?: string): Promise<{ success: boolean; text: string }> {
    if (!this.workspacePath) {
      return { success: false, text: "Workspace not initialized" };
    }
    const workspacePath = this.workspacePath;
    const generation = this.workspaceGeneration;
    try {
      const output = await this.executor.diff(workspacePath, from, to);
      if (generation !== this.workspaceGeneration) {
        return { success: false, text: "Workspace changed while running diff. Retry with the intended workspace." };
      }
      if (output.exitCode !== 0) {
        return { success: false, text: mapErrorToLLMMessage(output.stderr) };
      }
      const stdout = output.stdout.replace(/\x1b\[[0-9;]*m/g, '').trim();
      const target = to ?? "current workspace";
      return { success: true, text: stdout || `No changes between ${from} and ${target}.` };
    } catch (error) {
      if (generation !== this.workspaceGeneration) {
        return { success: false, text: "Workspace changed while running diff. Retry with the intended workspace." };
      }
      const msg = error instanceof Error ? error.message : String(error);
      return { success: false, text: `Diff error: ${msg}` };
    }
  }

  /**
   * Check whether there are file changes between two snapshots.
   *
   * Fail-closed: when the diff cannot be determined (diff command fails,
   * daemon error, exception), assume changes exist so callers that gate
   * checkpoint creation on this do not silently skip a checkpoint.
   *
   * @returns `true` if changes exist or cannot be determined, `false` only
   *          when the diff was successfully produced and shows no changes.
   */
  public async hasChanges(from: string, to: string): Promise<boolean> {
    if (!this.workspacePath) return false;
    try {
      const output = await this.executor.diff(this.workspacePath, from, to);
      if (output.exitCode !== 0) return true;
      const stdout = output.stdout.replace(/\x1b\[[0-9;]*m/g, '').trim();
      // CLI outputs "No differences found." when identical
      return stdout.length > 0 && !stdout.startsWith("No differences");
    } catch {
      return true;
    }
  }

  /**
   * Query the daemon and workspace status.
   *
   * @returns A {@link StatusReport}.
   */
  public async getStatus(): Promise<StatusReport> {
    const workspacePath = this.workspacePath;
    const generation = this.workspaceGeneration;
    try {
      const output = await this.executor.status(workspacePath ?? undefined);
      if (workspacePath !== null && generation !== this.workspaceGeneration) {
        return {
          success: false,
          daemonRunning: false,
          message: "Workspace changed while checking status. Retry with the intended workspace.",
        };
      }

      if (output.exitCode !== 0) {
        return {
          success: false,
          daemonRunning: false,
          message: mapErrorToLLMMessage(output.stderr),
        };
      }

      return {
        success: true,
        daemonRunning: true,
        message: output.stdout,
      };
    } catch (error) {
      if (workspacePath !== null && generation !== this.workspaceGeneration) {
        return {
          success: false,
          daemonRunning: false,
          message: "Workspace changed while checking status. Retry with the intended workspace.",
        };
      }
      const msg = error instanceof Error ? error.message : String(error);
      return {
        success: false,
        daemonRunning: false,
        message: `Status error: ${msg}`,
      };
    }
  }

  /**
   * Clean up old snapshots, keeping the most recent N.
   *
   * @param keep - Number of snapshots to keep (defaults to 20 if unset).
   * @returns A {@link CleanupResult}.
   */
  public async cleanup(keep?: number): Promise<CleanupResult> {
    if (!this.workspacePath) {
      return { success: false, removedCount: 0, remainingCount: 0, message: "Workspace not initialized" };
    }

    const keepCount = keep ?? 20;
    const workspacePath = this.workspacePath;
    const generation = this.workspaceGeneration;

    try {
      const output = await this.executor.cleanup(workspacePath, keepCount);

      if (output.exitCode !== 0) {
        return {
          success: false,
          removedCount: 0,
          remainingCount: generation === this.workspaceGeneration ? this.store.count : 0,
          message: mapErrorToLLMMessage(output.stderr),
        };
      }

      // The cache may never have seen all snapshots removed by the daemon.
      const summary = output.stdout
        .replace(/\x1b\[[0-9;]*m/g, "")
        .match(/^(?:✓ )?Cleaned up (\d+) snapshot\(s\):$/m);
      await this.refreshSnapshotCache(workspacePath, generation);

      return {
        success: true,
        removedCount: summary ? Number(summary[1]) : 0,
        remainingCount: generation === this.workspaceGeneration ? this.store.count : 0,
        message: output.stdout || `Cleanup completed, keeping ${keepCount} snapshots`,
      };
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      return {
        success: false,
        removedCount: 0,
        remainingCount: generation === this.workspaceGeneration ? this.store.count : 0,
        message: `Cleanup error: ${msg}`,
      };
    }
  }

  // -----------------------------------------------------------------------
  // Accessors
  // -----------------------------------------------------------------------

  /**
   * Return the current workspace path, or `null` if not initialized.
   */
  public getWorkspacePath(): string | null {
    return this.workspacePath;
  }

  /**
   * Return the binding generation, incremented whenever the workspace binding changes.
   */
  public getWorkspaceGeneration(): number {
    return this.workspaceGeneration;
  }

  /**
   * Return the internal snapshot store (for testing or advanced usage).
   */
  public getStore(): SnapshotStore {
    return this.store;
  }

  // -----------------------------------------------------------------------
  // Private helpers
  // -----------------------------------------------------------------------

  private async setupWorkspace(workspacePath: string, checkStatus: boolean): Promise<boolean> {
    if (this.targetWorkspacePath !== workspacePath) {
      // Retire the previous binding before the first await so in-flight
      // operations cannot continue using the old workspace or leak its cache.
      this.retireWorkspaceBinding(workspacePath);
    }
    const generation = this.workspaceGeneration;
    const attempt = ++this.setupAttempt;

    try {
      if (checkStatus) {
        const status = await this.executor.status(workspacePath);
        if (generation !== this.workspaceGeneration) return false;
        if (status.exitCode === 0) return await this.activateWorkspace(workspacePath, generation);
        // Only filesystem paths can be initialized via `ws-ckpt init`. Falling
        // through with a bare workspace ID would invoke `ws-ckpt init` against a
        // same-named local directory in cwd instead of failing the ID lookup.
        if (!isWorkspacePathSelector(workspacePath)) {
          const detail = status.stderr.trim() || status.stdout.trim() || `exit ${status.exitCode}`;
          console.error(
            `[ws-ckpt] Workspace ID is not registered or status check failed (${workspacePath}): ${detail}`,
          );
          this.revokeWorkspaceBinding(generation, attempt);
          return false;
        }
      } else if (!isWorkspacePathSelector(workspacePath)) {
        console.error(
          `[ws-ckpt] Cannot initialize bare workspace ID without a filesystem path: ${workspacePath}`,
        );
        this.revokeWorkspaceBinding(generation, attempt);
        return false;
      }

      const output = await this.executor.init(workspacePath);
      if (generation !== this.workspaceGeneration) return false;
      if (output.exitCode === 0) {
        console.log(`[ws-ckpt] Workspace initialized: ${workspacePath}`);
      } else if (!output.stderr.includes("AlreadyInitialized") && !output.stderr.includes("already initialized")) {
        console.error(`[ws-ckpt] Failed to initialize workspace: ${output.stderr}`);
        this.revokeWorkspaceBinding(generation, attempt);
        return false;
      }
      return await this.activateWorkspace(workspacePath, generation);
    } catch (error) {
      this.revokeWorkspaceBinding(generation, attempt);
      throw error;
    }
  }

  private retireWorkspaceBinding(targetWorkspacePath: string | null): void {
    this.targetWorkspacePath = targetWorkspacePath;
    this.workspacePath = null;
    this.replaceSnapshotCache([]);
    ++this.workspaceGeneration;
  }

  private revokeWorkspaceBinding(generation: number, attempt: number): void {
    if (generation !== this.workspaceGeneration || attempt !== this.setupAttempt) return;
    this.retireWorkspaceBinding(null);
  }

  private async activateWorkspace(workspacePath: string, generation: number): Promise<boolean> {
    const cacheRevision = this.cacheRevision;
    const snapshots = await this.fetchSnapshotCache(workspacePath);
    if (generation !== this.workspaceGeneration) return false;
    this.workspacePath = workspacePath;
    // Preserve newer cache updates from overlapping same-workspace operations.
    if (snapshots && cacheRevision === this.cacheRevision) this.replaceSnapshotCache(snapshots);
    return true;
  }

  private async refreshSnapshotCache(workspacePath: string, generation: number): Promise<void> {
    if (generation !== this.workspaceGeneration) return;
    const cacheRevision = this.cacheRevision;
    const snapshots = await this.fetchSnapshotCache(workspacePath);
    if (snapshots && generation === this.workspaceGeneration && cacheRevision === this.cacheRevision) {
      this.replaceSnapshotCache(snapshots);
    }
  }

  private replaceSnapshotCache(snapshots: SnapshotInfo[]): void {
    this.store.setAll(snapshots);
    ++this.cacheRevision;
  }

  private async fetchSnapshotCache(workspacePath: string): Promise<SnapshotInfo[] | undefined> {
    try {
      const output = await this.executor.list(workspacePath, "json");
      if (output.exitCode === 0) {
        return this.parseSnapshotList(output.stdout);
      }
    } catch {
      // Keep the existing cache if the list is unavailable or invalid.
    }
  }

  /**
   * Parse the JSON output of `ws-ckpt list --format json`.
   *
   * Expected format: a JSON array of snapshot objects.
   */
  private parseSnapshotList(stdout: string): SnapshotInfo[] {
    let data: unknown;
    try {
      data = JSON.parse(stdout);
    } catch {
      throw new Error("Invalid snapshot list JSON");
    }
    if (!Array.isArray(data)) {
      throw new Error("Invalid snapshot list: expected an array");
    }
    return data.map((item: Record<string, unknown>, index: number) => {
      if (!item || typeof item !== "object" || Array.isArray(item)
          || typeof (item.snapshot ?? item.id) !== "string"
          || !(item.snapshot ?? item.id)) {
        throw new Error(`Invalid snapshot list entry at index ${index}`);
      }
      // Fields live under item.meta in the current CLI format;
      // fall back to top-level for backward compatibility.
      const meta = (item.meta ?? {}) as Record<string, unknown>;
      const missing = meta.missing ?? item.missing;
      const pinned = meta.pinned ?? item.pinned;
      return {
        missing: typeof missing === "boolean" ? missing : undefined,
        pinned: typeof pinned === "boolean" ? pinned : undefined,
        snapshot: String(item.snapshot ?? item.id ?? ""),
        message: (meta.message ?? item.message) ? String(meta.message ?? item.message) : undefined,
        metadata: (meta.metadata ?? item.metadata) as Record<string, unknown> | undefined,
        createdAt: String(
          meta.created_at ?? meta.createdAt
          ?? item.created_at ?? item.createdAt
          ?? new Date().toISOString(),
        ),
        detail: item.detail === "summary" ? "summary" : "full",
        omittedFields: Array.isArray(item.omitted_fields)
          ? item.omitted_fields.map(String)
          : undefined,
      };
    });
  }

}
