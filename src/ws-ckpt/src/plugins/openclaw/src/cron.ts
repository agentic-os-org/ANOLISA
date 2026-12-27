import { isUtf8 } from "node:buffer";
import { accessSync, constants, lstatSync, mkdirSync, realpathSync, rmdirSync, statSync } from "fs";
import { tmpdir } from "os";
import { delimiter, dirname, isAbsolute, join } from "path";
import { runCrontab } from "./commands.js";

// Fields exclude # and = so a validated schedule is always recognizable
// as a plugin-owned crontab line by CRON_JOB below.
const CRON_RE = /^[^\s#=]+(?:[ \t]+[^\s#=]+){4}$/;
// Validator policy, separate from ownership matching: CRON_JOB would
// still match some control-character fields (e.g. DEL), so this explicit
// check is what keeps such schedules out.
const CONTROL_RE = /[\u0000-\u0008\u000b-\u001f\u007f]/;
const LINE_BREAK_RE = /[\n\r]/;
const UNSAFE_SCHEDULE_RE = /[\n\r%]/;
// Cron pairs backslashes before %, so a literal backslash before % cannot be
// escaped reliably; such workspaces are rejected instead.
const UNSAFE_WORKSPACE_RE = /\\%/;
// Per-user lock directory shared with the Hermes plugin. A dedicated `.lockdir`
// path avoids colliding with legacy Hermes `ws-ckpt-cron.lock` regular files
// left on upgraded hosts and isolates crontabs owned by different UIDs.
export const LOCK_DIR = join(
  tmpdir(),
  `ws-ckpt-cron-${typeof process.getuid === "function" ? process.getuid() : "user"}.lockdir`,
);
const SYNC_RETRIES = 3;

export function trimCronPadding(expr: string): string {
  return expr.replace(/^[ \t]+|[ \t]+$/g, "");
}

export function dedupeCronSchedules(schedules: string[]): string[] {
  const seen = new Set<string>();
  const unique: string[] = [];
  for (const entry of schedules) {
    const normalized = trimCronPadding(entry);
    if (!seen.has(normalized)) {
      seen.add(normalized);
      unique.push(normalized);
    }
  }
  return unique;
}

function scheduleIndex(schedules: string[], expr: string): number {
  // Prefer the exact saved entry; older configs may retain different padding.
  const exact = schedules.indexOf(expr);
  if (exact >= 0) return exact;
  const normalized = trimCronPadding(expr);
  return schedules.findIndex((entry) => typeof entry === "string" && trimCronPadding(entry) === normalized);
}

export function validateCronExpr(expr: string): boolean {
  if (UNSAFE_SCHEDULE_RE.test(expr) || CONTROL_RE.test(expr)) return false;
  return CRON_RE.test(trimCronPadding(expr));
}

// Read the five schedule fields and the single launcher word emitted by either plugin.
// A quoted launcher can contain an apostrophe escaped by shellQuote or Python's shlex.quote.
const CRON_JOB = /^[ \t]*(?:[^\s#=]+[ \t]+){5}('(?:[^']|'\\''|'"'"')*'|[\w@%+=:,./-]+) /;

function shellQuote(s: string): string {
  return "'" + s.replace(/'/g, "'\\''") + "'";
}

function quoteShellPath(value: string): string {
  return /^[A-Za-z0-9_@%+=:,./-]+$/.test(value) ? value : shellQuote(value);
}

function physicalCwd(): string | null {
  // Node can cache process.cwd() across an external directory rename.
  // Resolve only the launch directory, preserving the selector's spelling.
  try {
    // Decoding first can silently point to a sibling containing a literal U+FFFD.
    const raw = realpathSync.native(".", "buffer");
    if (!isUtf8(raw)) {
      console.warn("[ws-ckpt] Cannot schedule snapshots here. Use a working directory with a valid UTF-8 path.");
      return null;
    }
    return raw.toString("utf8");
  } catch {
    return null;
  }
}

function resolveCronBinary(): string | null {
  // Mirror execFile's Unix PATH search so cron's restricted PATH cannot change the target.
  for (const directory of (process.env.PATH ?? "/usr/bin:/bin").split(delimiter)) {
    let absoluteDirectory = directory;
    if (!isAbsolute(directory)) {
      const cwd = physicalCwd();
      if (cwd === null) return null;
      absoluteDirectory = directory ? `${cwd}/${directory}` : cwd;
    }
    const binary = `${absoluteDirectory}/ws-ckpt`;
    try {
      accessSync(binary, constants.X_OK);
      if (!statSync(binary).isFile()) continue;
    } catch {
      continue;
    }
    // Keep the launcher path to avoid pinning an old release; reject cron-special characters.
    return /[\n\r%]/.test(binary) ? null : binary;
  }
  return null;
}

// Mirrors the CLI's generated-ID grammar: ws- plus six lowercase hex digits,
// optionally a u32 collision suffix without leading zeros (ws-abc123-2).
const WS_ID_RE = /^ws-[0-9a-f]{6}(?:-(0|[1-9][0-9]*))?$/;

function isGeneratedWsId(workspace: string): boolean {
  const match = WS_ID_RE.exec(workspace);
  if (match === null) return false;
  const suffix = match[1];
  return suffix === undefined || Number(suffix) <= 0xffffffff;
}

// Match the CLI's selector in the plugin's cwd, before cron changes it.
function cronWorkspace(workspace: string): string | null {
  // Match Rust's Unicode whitespace check. JS trim() misses U+0085 (NEL).
  if (!/\P{White_Space}/u.test(workspace)) return null;
  if (isAbsolute(workspace) || isGeneratedWsId(workspace)) return workspace;
  const cwd = physicalCwd();
  if (cwd === null) return null;
  if (workspace === ".") return cwd;
  if (workspace === "..") return dirname(cwd);
  // path.join would collapse symlink/.. before the filesystem sees it.
  return cwd === "/" ? `/${workspace}` : `${cwd}/${workspace}`;
}

function snapshotArgs(workspace: string, idFlag: "-s" | "-i"): string {
  // Vixie cron turns unescaped % into newlines (stdin) even inside single quotes.
  const quotedWs = shellQuote(workspace).replace(/%/g, "\\%");
  return (
    `checkpoint -w ${quotedWs} ${idFlag} "cron-$(date +\\%s)"` +
    ` -m "scheduled snapshot"` +
    ` --metadata '{"auto":true,"type":"cron"}'` +
    ` >/dev/null 2>&1`
  );
}

function buildCronLine(workspace: string, schedule: string, binary: string): string {
  return `${schedule} ${shellQuote(binary)} ${snapshotArgs(workspace, "-s")}`;
}

export interface CronLockError {
  kind: "timeout" | "os_error";
  lockPath: string;
  message: string;
  osError?: string;
}

export interface CronSyncDiagnostics {
  lockError?: CronLockError;
}

export interface CronSyncOptions {
  /** Per-call sink populated when cron lock acquisition fails. */
  diagnostics?: CronSyncDiagnostics;
  /** Suppress default console.warn inside withLock when the caller logs the diagnostic itself. */
  suppressLockWarning?: boolean;
}

type LockOutcome =
  | { ok: true }
  | { ok: false; lockError?: CronLockError };

function formatOsError(error: unknown): string {
  const err = error as NodeJS.ErrnoException | undefined;
  const code = typeof err?.code === "string" && err.code ? err.code : undefined;
  const message = error instanceof Error ? error.message : String(error);
  if (code && !message.includes(code)) {
    return message ? `${code}: ${message}` : code;
  }
  return message || code || "unknown OS error";
}

function formatLockTimeoutError(lockPath: string): string {
  const quotedPath = quoteShellPath(lockPath);
  return (
    `Timed out acquiring cron lock directory ${lockPath}: another sync may ` +
    "be running or a previous holder exited without releasing it. Confirm " +
    `no live holder process is running, then run \`rmdir ${quotedPath}\`.`
  );
}

function formatLockObstructionError(lockPath: string, kind: string): string {
  const quotedPath = quoteShellPath(lockPath);
  return (
    `Timed out acquiring cron lock directory ${lockPath}: the path is occupied ` +
    `by a ${kind}, not a directory. Confirm no live holder process is running, ` +
    `then remove it with \`rm ${quotedPath}\`.`
  );
}

function lockPathObstructionKind(lockPath: string): string | null {
  try {
    const info = lstatSync(lockPath);
    if (info.isDirectory()) return null;
    if (info.isSymbolicLink()) return "symbolic link";
    if (info.isFile()) return "regular file";
    return "non-directory entry";
  } catch {
    return null;
  }
}

function formatLockOsError(lockPath: string, osError: string): string {
  const quotedPath = quoteShellPath(lockPath);
  return (
    `Failed to create cron lock directory ${lockPath} (${osError}). ` +
    "Check parent directory permissions and filesystem state; if a stale " +
    "lock directory exists after confirming no live holder process is " +
    `running, run \`rmdir ${quotedPath}\`.`
  );
}

async function withLock(
  fn: () => Promise<boolean>,
  options?: CronSyncOptions,
): Promise<LockOutcome> {
  const maxWait = 5000;
  const interval = 50;
  let waited = 0;
  let acquired = false;
  while (!acquired) {
    try {
      mkdirSync(LOCK_DIR, { mode: 0o700 });
      acquired = true;
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      // A read-modify-write without ownership can overwrite another caller.
      if (code !== "EEXIST") {
        const osError = formatOsError(error);
        const lockError: CronLockError = {
          kind: "os_error",
          lockPath: LOCK_DIR,
          message: formatLockOsError(LOCK_DIR, osError),
          osError,
        };
        if (options?.diagnostics) options.diagnostics.lockError = lockError;
        if (!options?.suppressLockWarning) {
          console.warn(`[ws-ckpt] ${lockError.message}`);
        }
        return { ok: false, lockError };
      }
      if (waited >= maxWait) {
        const obstructionKind = lockPathObstructionKind(LOCK_DIR);
        const lockError: CronLockError = {
          kind: "timeout",
          lockPath: LOCK_DIR,
          message: obstructionKind
            ? formatLockObstructionError(LOCK_DIR, obstructionKind)
            : formatLockTimeoutError(LOCK_DIR),
        };
        if (options?.diagnostics) options.diagnostics.lockError = lockError;
        if (!options?.suppressLockWarning) {
          console.warn(`[ws-ckpt] ${lockError.message}`);
        }
        return { ok: false, lockError };
      }
      await new Promise((r) => setTimeout(r, interval));
      waited += interval;
    }
  }
  try {
    const succeeded = await fn();
    return succeeded ? { ok: true } : { ok: false };
  } finally {
    // Acquisition failures return before entering the operation or its cleanup.
    if (acquired) {
      try {
        rmdirSync(LOCK_DIR);
      } catch {
        /* already removed */
      }
    }
  }
}

// Invalid UTF-8 records must never match a selector containing a literal U+FFFD.
type CrontabLine = string | Buffer;

async function readCrontab(): Promise<CrontabLine[] | null> {
  const result = await runCrontab(["-l"], { timeout: 10_000 });
  if (result.exitCode !== 0) {
    if (result.exitCode === 1 && result.stderr.includes("no crontab for")) {
      return [];
    }
    return null;
  }
  const { stdout } = result;
  if (typeof stdout === "string") return stdout.split("\n").filter(Boolean);

  // A mixed-encoding table can still contain UTF-8 jobs owned by this plugin.
  const lines: CrontabLine[] = [];
  for (let start = 0; start < stdout.length;) {
    const lf = stdout.indexOf(0x0a, start);
    const end = lf < 0 ? stdout.length : lf;
    if (end > start) {
      const line = stdout.subarray(start, end);
      lines.push(isUtf8(line) ? line.toString("utf8") : line);
    }
    start = end + 1;
  }
  return lines;
}

function crontabContent(lines: CrontabLine[]): string | Buffer {
  if (!lines.length) return "";
  if (!lines.some(Buffer.isBuffer)) return lines.join("\n") + "\n";
  const lf = Buffer.from("\n");
  return Buffer.concat(lines.flatMap((line) => [
    typeof line === "string" ? Buffer.from(line, "utf8") : line,
    lf,
  ]));
}

async function writeCrontab(lines: CrontabLine[]): Promise<boolean> {
  const content = crontabContent(lines);
  const result = await runCrontab(["-"], { input: content, timeout: 10_000 });
  return result.exitCode === 0;
}

function matchesWorkspace(line: string, workspace: string, target: string): boolean {
  const job = CRON_JOB.exec(line);
  if (!job) return false;
  const launcher = job[1].replace(/^'|'$/g, "");
  if (launcher !== "ws-ckpt" && !(launcher.startsWith("/") && launcher.endsWith("/ws-ckpt"))) {
    return false;
  }
  // Ignore only the CR in a CRLF ending, keeping unrelated records intact.
  const args = line.slice(job[0].length).replace(/\r$/, "");
  // Older jobs used the literal relative selector or the original -i flag.
  const matches = (selector: string) =>
    args === snapshotArgs(selector, "-s") || args === snapshotArgs(selector, "-i");
  return matches(target) || (target !== workspace && matches(workspace));
}

export type ParseResult = { schedules: string[] } | { error: string };

export function parseSchedulesUpdate(value: string, current: string[]): ParseResult {
  const trimmedInput = value.trim();
  const spaceIdx = trimmedInput.indexOf(" ");
  const subAction = (spaceIdx >= 0 ? trimmedInput.slice(0, spaceIdx) : trimmedInput).toLowerCase();
  let subVal = spaceIdx >= 0 ? trimmedInput.slice(spaceIdx + 1).trim() : "";
  if (subVal.length >= 2 && subVal[0] === subVal[subVal.length - 1] && (subVal[0] === '"' || subVal[0] === "'")) {
    subVal = subVal.slice(1, -1);
  }

  const result = [...new Set(current)];
  if (subAction === "add") {
    const normalized = trimCronPadding(subVal);
    if (!normalized) return { error: "add requires a cron expression" };
    if (!validateCronExpr(subVal)) {
      return { error: `Invalid cron expression: "${subVal}". Expected 5 fields, e.g. "0 * * * *"` };
    }
    if (scheduleIndex(result, subVal) < 0) result.push(normalized);
  } else if (subAction === "remove") {
    const normalized = trimCronPadding(subVal);
    if (!normalized) return { error: "remove requires a cron expression" };
    const idx = scheduleIndex(result, subVal);
    if (idx < 0) return { error: `"${normalized}" not found in current schedules` };
    result.splice(idx, 1);
  } else if (subAction === "set") {
    try {
      const parsed = JSON.parse(subVal);
      if (!Array.isArray(parsed)) throw new Error("not an array");
      const normalizedList: string[] = [];
      for (let idx = 0; idx < parsed.length; idx++) {
        const e = parsed[idx];
        if (typeof e !== "string") {
          const kind = e === null ? "null" : Array.isArray(e) ? "array" : typeof e;
          return { error: `cronSchedules[${idx}] must be a string; got ${kind}` };
        }
        if (!validateCronExpr(e)) {
          return { error: `Invalid cron expression in array: "${e}"` };
        }
        normalizedList.push(trimCronPadding(e));
      }
      return { schedules: [...new Set(normalizedList)] };
    } catch {
      return { error: "set requires a JSON array, e.g. '[\"0 * * * *\"]'" };
    }
  } else {
    return { error: `Unknown cronSchedules sub-action: ${subAction}. Use: add "EXPR", remove "EXPR", or set '["EXPR"]'` };
  }
  return { schedules: result };
}

// Preserve request order before competing for the filesystem lock. A move
// removes and then installs entries; a newer schedule update must run after both.
let pendingUpdate: Promise<void> = Promise.resolve();

function queueUpdate<T>(update: () => Promise<T>): Promise<T> {
  const result = pendingUpdate.then(update);
  pendingUpdate = result.then(() => undefined, () => undefined);
  return result;
}

export class CrontabManager {
  static async sync(
    workspace: string,
    schedules: string[],
    options?: CronSyncOptions,
  ): Promise<boolean> {
    return queueUpdate(async () => (await this.syncOnce(workspace, schedules, options)).ok);
  }

  private static async syncOnce(
    workspace: string,
    schedules: string[],
    options?: CronSyncOptions,
  ): Promise<LockOutcome> {
    if (options?.diagnostics) options.diagnostics.lockError = undefined;
    const target = cronWorkspace(workspace);
    if (target === null) return { ok: false };
    return withLock(async () => {
      // Fail closed: never touch the crontab when an interpolated value
      // could split a line or inject stdin via % (see buildCronLine).
      if (
        LINE_BREAK_RE.test(target) ||
        schedules.some((s) => !validateCronExpr(s))
      ) {
        return false;
      }
      // A backslash before % cannot reach the job intact, so refuse to
      // install new lines for it; removal (empty schedules) still drops
      // entries the exact ownership match recognizes.
      if (schedules.length > 0 && UNSAFE_WORKSPACE_RE.test(target)) {
        return false;
      }
      const binary = schedules.length > 0 ? resolveCronBinary() : "";
      if (binary === null) return false;
      const lines = await readCrontab();
      if (lines === null) return false;
      const kept = lines.filter(
        (line) => typeof line !== "string" || !matchesWorkspace(line, workspace, target),
      );
      for (const s of dedupeCronSchedules(schedules)) {
        kept.push(buildCronLine(target, s, binary));
      }
      return writeCrontab(kept);
    }, options);
  }

  static async remove(workspace: string, options?: CronSyncOptions): Promise<boolean> {
    return CrontabManager.sync(workspace, [], options);
  }

  static async syncWithRetry(
    workspace: string,
    schedules: string[],
    retries = SYNC_RETRIES,
    options?: CronSyncOptions,
  ): Promise<boolean> {
    return queueUpdate(async () => (await this.retrySync(workspace, schedules, retries, options)).ok);
  }

  private static async retrySync(
    workspace: string,
    schedules: string[],
    retries: number,
    options?: CronSyncOptions,
  ): Promise<LockOutcome> {
    for (let i = 0; i < retries; i++) {
      const outcome = await this.syncOnce(workspace, schedules, options);
      if (outcome.ok || outcome.lockError) return outcome;
    }
    return { ok: false };
  }

  static async removeWithRetry(
    workspace: string,
    retries = SYNC_RETRIES,
    options?: CronSyncOptions,
  ): Promise<boolean> {
    return CrontabManager.syncWithRetry(workspace, [], retries, options);
  }

  static async migrate(
    oldWorkspace: string,
    newWorkspace: string,
    schedules: string[],
  ): Promise<string[]> {
    return queueUpdate(async () => {
      const warnings: string[] = [];
      if (oldWorkspace && oldWorkspace !== newWorkspace) {
        const removeResult = await this.retrySync(oldWorkspace, [], SYNC_RETRIES);
        if (!removeResult.ok) {
          if (removeResult.lockError) {
            warnings.push(
              `WARNING: Failed to remove cron entries for old workspace ${oldWorkspace}: ` +
              removeResult.lockError.message,
            );
          } else {
            warnings.push(
              `WARNING: Failed to remove cron entries for old workspace ${oldWorkspace}. ` +
              `Run \`crontab -e\` to manually remove lines containing -w '${oldWorkspace}'.`,
            );
          }
        }
      }
      if (schedules.length > 0) {
        const installResult = await this.retrySync(newWorkspace, schedules, SYNC_RETRIES);
        if (!installResult.ok) {
          if (installResult.lockError) {
            warnings.push(
              `WARNING: Failed to install cron entries for ${newWorkspace}: ` +
              installResult.lockError.message,
            );
          } else {
            warnings.push(
              `WARNING: Failed to install cron entries for ${newWorkspace}. ` +
              `Cron snapshots will not run until next session start or manual retry.`,
            );
          }
        }
      }
      return warnings;
    });
  }

  static async listInstalled(workspace: string): Promise<string[]> {
    const target = cronWorkspace(workspace);
    if (target === null) return [];
    const lines = await readCrontab();
    if (lines === null) return [];
    const result: string[] = [];
    for (const line of lines) {
      if (typeof line !== "string" || !matchesWorkspace(line, workspace, target)) continue;
      const parts = line.replace(/^[ \t]+/, "").split(/\s+/);
      if (parts.length >= 5) result.push(parts.slice(0, 5).join(" "));
    }
    return result;
  }
}
