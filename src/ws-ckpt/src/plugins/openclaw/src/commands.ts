/**
 * Command executor for the ws-ckpt plugin.
 *
 * Wraps all `ws-ckpt` CLI invocations using `child_process.execFile`.
 * Each method constructs the appropriate CLI arguments, executes the
 * command, and returns a typed {@link CommandOutput}.
 */

import { execFile } from "child_process";
import { writeFileSync, unlinkSync, mkdtempSync, rmdirSync } from "fs";
import { isAbsolute, join } from "path";
import { tmpdir } from "os";
import { promisify } from "util";
import type { CommandOutput } from "./types.js";
import { pluginState } from "./state.js";

const execFileAsync = promisify(execFile);

/** Allows the daemon's 180 s bounded reclamation plus RPC overhead. */
const DEFAULT_TIMEOUT_MS = 240_000;

/**
 * Largest CLI output captured per stream. execFile's default is only
 * 1 MiB, well below legitimate output: a single daemon response frame
 * may be 16 MiB (`MAX_FRAME_SIZE`), and `ws-ckpt list` aggregates every
 * page into one stdout stream when `--limit`/`--cursor` are omitted.
 * Matches the 64 MiB response cap cosh-ng's own CkptClient applies.
 */
const MAX_OUTPUT_BYTES = 64 * 1024 * 1024;

/** The ws-ckpt CLI binary name. */
const WS_CKPT_BIN = "ws-ckpt";

/**
 * Usage error synthesized when neither an explicit workspace nor a
 * configured default exists. The daemon is never queried in this case,
 * so consumers must report it as a configuration problem, not a
 * connectivity failure. Exported so the config view quotes the exact
 * same guidance the update path surfaces via stderr.
 */
export const NO_WORKSPACE_SPECIFIED_MSG =
  "No workspace specified: pass workspace explicitly or set plugins.entries.ws-ckpt.config.workspace.";

function pushOption(args: string[], flag: string, value: string): void {
  // Attach leading-dash values (e.g. "-dir", "--help", "-V", "-1") to their
  // flag with "=" so clap always binds them as the option's value instead of
  // parsing them as standalone flags. Keep `[flag, value]` otherwise.
  if (value.startsWith("-")) {
    args.push(`${flag}=${value}`);
  } else {
    args.push(flag, value);
  }
}

const SURROGATE_ESCAPE_BASE = 0xdc00;

function utf8SequenceLength(lead: number): number {
  if (lead >= 0xc2 && lead <= 0xdf) return 2;
  if (lead >= 0xe0 && lead <= 0xef) return 3;
  if (lead >= 0xf0 && lead <= 0xf4) return 4;
  return 0;
}

/**
 * Decode crontab bytes losslessly: valid UTF-8 decodes normally, while
 * invalid bytes map to lone surrogates U+DC80..U+DCFF so unrelated
 * non-UTF-8 records round-trip unchanged (Python's surrogateescape).
 */
function decodeCrontabBytes(data: Buffer): string {
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  try {
    return decoder.decode(data);
  } catch {
    // Fall through to the lossless per-sequence decoder.
  }
  let out = "";
  let index = 0;
  while (index < data.length) {
    const byte = data[index];
    if (byte < 0x80) {
      out += String.fromCharCode(byte);
      index += 1;
      continue;
    }
    const length = utf8SequenceLength(byte);
    if (length > 0 && index + length <= data.length) {
      try {
        out += decoder.decode(data.subarray(index, index + length));
        index += length;
        continue;
      } catch {
        // Invalid sequence: escape the lead byte and continue with the next.
      }
    }
    out += String.fromCharCode(SURROGATE_ESCAPE_BASE + byte);
    index += 1;
  }
  return out;
}

/** Encode text produced by decodeCrontabBytes back to the original bytes. */
function encodeCrontabBytes(text: string): Buffer {
  const parts: Buffer[] = [];
  let pending = "";
  for (const char of text) {
    const code = char.codePointAt(0)!;
    if (code >= SURROGATE_ESCAPE_BASE + 0x80 && code <= SURROGATE_ESCAPE_BASE + 0xff) {
      if (pending) {
        parts.push(Buffer.from(pending, "utf8"));
        pending = "";
      }
      parts.push(Buffer.from([code - SURROGATE_ESCAPE_BASE]));
    } else {
      pending += char;
    }
  }
  if (pending) parts.push(Buffer.from(pending, "utf8"));
  return Buffer.concat(parts);
}

function decodeCrontabOutput(value: unknown): string {
  if (Buffer.isBuffer(value)) return decodeCrontabBytes(value);
  return value == null ? "" : String(value);
}

function formatExecError(error: unknown, command: string): CommandOutput {
  const err = (typeof error === "object" && error !== null ? error : {}) as {
    code?: number | string | null;
    signal?: string | null;
    killed?: boolean;
    cmd?: string;
    stdout?: string | Buffer;
    stderr?: string | Buffer;
    message?: string;
  };
  const rawStderr = err.stderr != null ? decodeCrontabOutput(err.stderr) : "";
  const rawMessage = typeof err.message === "string" ? err.message : "";
  const trimmedMessage = rawMessage.trim();
  const embedsCmd =
    typeof err.cmd === "string" &&
    err.cmd.trim().length > 0 &&
    rawMessage.includes(err.cmd);

  let stderr: string;
  if (rawStderr.trim()) {
    stderr = rawStderr;
  } else if (err.killed && err.signal) {
    stderr = `Command "${command}" terminated by ${err.signal} (possible timeout)`;
  } else if (err.signal) {
    stderr = `Command "${command}" terminated by ${err.signal}`;
  } else if (
    trimmedMessage &&
    !embedsCmd &&
    !/^Command failed:/i.test(trimmedMessage)
  ) {
    stderr = rawMessage;
  } else if (typeof err.code === "number") {
    stderr = `Command "${command}" exited with code ${err.code}`;
  } else if (typeof err.code === "string" && err.code.trim()) {
    stderr = `Command "${command}" failed (${err.code.trim()})`;
  } else {
    stderr = "Unknown command error";
  }

  return {
    exitCode: typeof err.code === "number" ? err.code : 1,
    stdout: err.stdout != null ? decodeCrontabOutput(err.stdout) : "",
    stderr,
  };
}

/**
 * Executes ws-ckpt CLI commands and returns structured output.
 *
 * All methods are async and resolve with a {@link CommandOutput} containing
 * the exit code, stdout, and stderr of the CLI invocation.
 */
export class CommandExecutor {
  private timeoutMs: number;

  // Explicit-workspace tools create new executors. Share even an in-flight
  // probe so concurrent hooks only launch one version check.
  private static checkpointVersion?: Promise<CommandOutput>;

  static resetCheckpointVersionForTests(version?: string): void {
    CommandExecutor.checkpointVersion = version === undefined
      ? undefined
      : Promise.resolve({ exitCode: 0, stdout: version, stderr: "" });
  }

  /**
   * Create a new CommandExecutor.
   *
   * @param timeoutMs - Timeout for each CLI invocation (default 240 s).
   */
  constructor(timeoutMs: number = DEFAULT_TIMEOUT_MS) {
    this.timeoutMs = timeoutMs;
  }

  // -----------------------------------------------------------------------
  // Phase 1 commands
  // -----------------------------------------------------------------------

  /**
   * Initialize a workspace for ws-ckpt management.
   *
   * Equivalent to: `ws-ckpt init --workspace <workspace>`
   *
   * @param workspace - Workspace directory path.
   */
  public async init(workspace: string): Promise<CommandOutput> {
    const args = ["init"];
    pushOption(args, "--workspace", workspace);
    return this.run(args);
  }

  /**
   * Create a checkpoint (snapshot) of the workspace.
   *
   * Equivalent to:
   * ```
   * ws-ckpt checkpoint --json --workspace <ws> --snapshot <id> [--message <msg>] [--metadata <json>]
   * ```
   *
   * @param workspace - Workspace directory path.
   * @param id        - Caller-provided snapshot identifier.
   * @param options   - Optional message and metadata.
   */
  public async checkpoint(
    workspace: string,
    id: string,
    options?: { message?: string; metadata?: string },
  ): Promise<CommandOutput> {
    const probe = CommandExecutor.checkpointVersion ??= this.run(["--version"]);
    const version = await probe;
    if (version.exitCode !== 0) {
      // A transient spawn failure must not disable checkpoints for the session.
      if (CommandExecutor.checkpointVersion === probe) CommandExecutor.checkpointVersion = undefined;
      return { ...version, stdout: "" };
    }
    const match = /^ws-ckpt (\d+)\.(\d+)\.\d+$/.exec(version.stdout.trim());
    if (!match || (Number(match[1]) === 0 && Number(match[2]) < 8)) {
      return { exitCode: 1, stdout: "", stderr: "Upgrade ws-ckpt to 0.8.0 or later to create checkpoints." };
    }

    const args = ["checkpoint", "--json"];
    pushOption(args, "--workspace", workspace);
    pushOption(args, "--snapshot", id);

    if (options?.message) {
      pushOption(args, "--message", options.message);
    }

    if (options?.metadata) {
      pushOption(args, "--metadata", options.metadata);
    }

    return this.run(args);
  }

  /**
   * Roll back the workspace to a specific snapshot or N ancestors back.
   *
   * @param workspace     - Workspace directory path.
   * @param target        - Snapshot identifier (mutually exclusive with numAncestors).
   * @param numAncestors  - Number of ancestors to traverse (mutually exclusive with target).
   * @param preview       - Show changes without executing the rollback.
   */
  public async rollback(
    workspace: string,
    target?: string,
    numAncestors?: number,
    preview: boolean = false,
  ): Promise<CommandOutput> {
    if (target && numAncestors !== undefined) {
      throw new Error("'target' and 'numAncestors' are mutually exclusive");
    }
    if (!target && numAncestors === undefined) {
      throw new Error("Either 'target' or 'numAncestors' is required");
    }
    const args = ["rollback"];
    pushOption(args, "--workspace", workspace);
    if (numAncestors !== undefined) {
      pushOption(args, "--num-ancestors", String(numAncestors));
    } else if (target) {
      pushOption(args, "--snapshot", target);
    }
    if (preview) {
      args.push("--preview");
    }
    return this.run(args);
  }

  /**
   * Delete a specific snapshot.
   *
   * Equivalent to: `ws-ckpt delete [--workspace <ws>] --snapshot <id> [--force]`
   *
   * @param snapshot  - Snapshot ID to delete.
   * @param options   - Optional workspace and force flag.
   */
  public async delete(
    snapshot: string,
    options?: { workspace?: string; force?: boolean },
  ): Promise<CommandOutput> {
    const args = ["delete"];

    if (options?.workspace) {
      pushOption(args, "--workspace", options.workspace);
    }

    pushOption(args, "--snapshot", snapshot);

    if (options?.force) {
      args.push("--force");
    }

    return this.run(args);
  }

  // -----------------------------------------------------------------------
  // Phase 2 commands
  // -----------------------------------------------------------------------

  /**
   * List all snapshots for a workspace.
   *
   * Equivalent to: `ws-ckpt list --workspace <ws> [--format <fmt>]`
   *
   * @param workspace - Workspace directory path.
   * @param format    - Output format: "table" or "json" (default "json").
   */
  public async list(workspace: string, format: "table" | "json" = "json"): Promise<CommandOutput> {
    const args = ["list"];
    pushOption(args, "--workspace", workspace);
    pushOption(args, "--format", format);
    return this.run(args);
  }

  /**
   * Show the diff between two snapshots, or between a snapshot and the current workspace.
   *
   * Equivalent to: `ws-ckpt diff --workspace <ws> --from <a> [--to <b>]`
   *
   * @param workspace - Workspace directory path.
   * @param from      - Source snapshot identifier or name.
   * @param to        - Target snapshot identifier or name. Omit to diff against current workspace.
   */
  public async diff(workspace: string, from: string, to?: string): Promise<CommandOutput> {
    const args = ["diff"];
    pushOption(args, "--workspace", workspace);
    pushOption(args, "--from", from);
    if (to) {
      pushOption(args, "--to", to);
    }
    return this.run(args);
  }

  /**
   * Query daemon and/or workspace status.
   *
   * Equivalent to: `ws-ckpt status [--workspace <ws>]`
   *
   * @param workspace - Optional workspace path for workspace-specific status.
   */
  public async status(workspace?: string, format?: "json"): Promise<CommandOutput> {
    const args = ["status"];
    if (workspace) {
      pushOption(args, "--workspace", workspace);
    }
    if (format) {
      pushOption(args, "--format", format);
    }
    return this.run(args);
  }

  /** Resolve a bare workspace selector using the daemon's registered path. */
  public async resolveWorkspacePath(
    workspace: string,
    { requireAbsolutePathOrId = false } = {},
  ): Promise<string> {
    const configHint = "Use an absolute path or a registered workspace ID.";
    // Mirror the CLI's ID-or-path distinction; a local directory with the
    // same name must not override the daemon's ID lookup. Dot entries are paths.
    if (isWorkspacePathSelector(workspace)) {
      if (requireAbsolutePathOrId && !isAbsolute(workspace)) throw new Error(configHint);
      return workspace;
    }
    try {
      const output = await this.status(workspace, "json");
      if (output.exitCode !== 0) throw new Error(output.stderr || output.stdout);
      const report = JSON.parse(output.stdout);
      const entries = report?.workspaces;
      const entry = Array.isArray(entries) && entries.length === 1 ? entries[0] : undefined;
      if (typeof entry?.path !== "string" || !isAbsolute(entry.path)) {
        throw new Error("expected one registered workspace with an absolute path");
      }
      // Status can resolve a bare relative directory as well as an ID.
      if (requireAbsolutePathOrId && entry.ws_id !== workspace) {
        throw new Error("selector does not match the registered workspace ID");
      }
      return entry.path;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      const hint = requireAbsolutePathOrId
        ? configHint
        : "Check daemon status or use the registered absolute path.";
      throw new Error(`Cannot resolve workspace ${JSON.stringify(workspace)}: ${detail}. ${hint}`);
    }
  }

  /**
   * Clean up old snapshots, keeping the most recent N.
   *
   * Equivalent to: `ws-ckpt cleanup --workspace <ws> [--keep <N>]`
   *
   * @param workspace - Workspace directory path.
   * @param keep      - Number of snapshots to keep.
   */
  public async cleanup(workspace: string, keep?: number): Promise<CommandOutput> {
    const args = ["cleanup"];
    pushOption(args, "--workspace", workspace);
    if (keep !== undefined) {
      pushOption(args, "--keep", String(keep));
    }
    return this.run(args);
  }

  /**
   * View or update **per-workspace** auto-cleanup config.
   * Maps to `ws-ckpt config -w <workspace> --format json [flags]`.
   *
   * Always uses `--format json`: text output isn't a contract and grepping
   * it conflated regex-miss / real-disabled / Count(0). The JSON shape is
   * versioned, so parse failures stay distinct from a real "disabled" state.
   *
   * Workspace resolution (mirrors `checkpoint` etc.): explicit `workspace`
   * arg → `pluginState.resolvedConfig.workspace` → else error (no silent
   * `-g` fallback; plugin ops are per-workspace by design). The result's
   * `usedWorkspace` names the ws actually changed.
   */
  public async config(
    workspace?: string,
    options?: {
      enableAutoCleanup?: boolean;
      disableAutoCleanup?: boolean;
      autoCleanupKeep?: string;
      reset?: boolean;
    },
  ): Promise<CommandOutput & { usedWorkspace?: string }> {
    const ws = workspace ?? pluginState.resolvedConfig?.workspace;
    if (!ws) {
      return {
        exitCode: 2,
        stdout: "",
        stderr: NO_WORKSPACE_SPECIFIED_MSG,
      };
    }
    const args = ["config"];
    pushOption(args, "-w", ws);
    args.push("--format", "json");
    if (options?.reset) {
      args.push("--reset");
    } else {
      if (options?.enableAutoCleanup) args.push("--enable-auto-cleanup");
      if (options?.disableAutoCleanup) args.push("--disable-auto-cleanup");
      if (options?.autoCleanupKeep !== undefined) {
        pushOption(args, "--auto-cleanup-keep", options.autoCleanupKeep);
      }
    }
    const out = await this.run(args);
    return { ...out, usedWorkspace: ws };
  }

  // -----------------------------------------------------------------------
  // Internal
  // -----------------------------------------------------------------------

  /**
   * Execute a ws-ckpt CLI command and return structured output.
   *
   * @param args - CLI arguments (excluding the binary name).
   * @returns A {@link CommandOutput} with exit code, stdout, and stderr.
   */
  private async run(args: string[]): Promise<CommandOutput> {
    try {
      const { stdout, stderr } = await execFileAsync(WS_CKPT_BIN, args, {
        timeout: this.timeoutMs,
        encoding: "utf-8",
        maxBuffer: MAX_OUTPUT_BYTES,
        env: { ...process.env, WS_CKPT_AGENT_NAME: "openclaw" },
      });

      return {
        exitCode: 0,
        stdout: stdout ?? "",
        stderr: stderr ?? "",
      };
    } catch (error: unknown) {
      // execFile rejects with an error that may contain exit code and output.
      return formatExecError(error, WS_CKPT_BIN);
    }
  }

}

export function isWorkspacePathSelector(workspace: string): boolean {
  return workspace === "." || workspace === ".." || /[/\\]/.test(workspace);
}

export function extractTiming(stdout: string): string {
  const match = stdout.match(/^(Completed in .+|Failed after .+)$/m);
  return match ? ` (${match[1]})` : "";
}

/**
 * Execute a crontab command. Returns structured output, never throws.
 * When input is provided, writes to a temp file and runs `crontab <file>`
 * instead of stdin — execFile does not support the input option.
 */
export async function runCrontab(
  args: string[],
  opts?: { input?: string; timeout?: number },
): Promise<CommandOutput> {
  const timeout = opts?.timeout ?? 10_000;

  if (opts?.input !== undefined) {
    let tmpDir: string | undefined;
    try {
      tmpDir = mkdtempSync(join(tmpdir(), "ws-ckpt-cron-"));
      const tmpFile = join(tmpDir, "crontab");
      writeFileSync(tmpFile, encodeCrontabBytes(opts.input));
      const { stdout, stderr } = await execFileAsync("crontab", [tmpFile], {
        timeout,
        encoding: "buffer",
      });
      return { exitCode: 0, stdout: decodeCrontabOutput(stdout), stderr: decodeCrontabOutput(stderr) };
    } catch (error: unknown) {
      return formatExecError(error, "crontab");
    } finally {
      if (tmpDir !== undefined) {
        try { unlinkSync(join(tmpDir, "crontab")); } catch { /* file may not exist */ }
        try { rmdirSync(tmpDir); } catch { /* cleanup best-effort */ }
      }
    }
  }

  try {
    const { stdout, stderr } = await execFileAsync("crontab", args, {
      timeout,
      encoding: "buffer",
    });
    return { exitCode: 0, stdout: decodeCrontabOutput(stdout), stderr: decodeCrontabOutput(stderr) };
  } catch (error: unknown) {
    return formatExecError(error, "crontab");
  }
}
