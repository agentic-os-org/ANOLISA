import { accessSync, constants, mkdirSync, rmdirSync, statSync } from "fs";
import { tmpdir } from "os";
import { delimiter, isAbsolute, join } from "path";
import { runCrontab } from "./commands.js";

const CRON_RE = /^\S+(?:[ \t]+\S+){4}$/;
const LINE_BREAK_RE = /[\n\r]/;
const UNSAFE_SCHEDULE_RE = /[\n\r%]/;
// Cron pairs backslashes before %, so a literal backslash before % cannot be
// escaped reliably; such workspaces are rejected instead.
const UNSAFE_WORKSPACE_RE = /\\%/;
const LOCK_DIR = join(tmpdir(), "ws-ckpt-cron.lock");
const SYNC_RETRIES = 3;

function trimCronPadding(expr: string): string {
  return expr.replace(/^[ \t]+|[ \t]+$/g, "");
}

function scheduleIndex(schedules: string[], expr: string): number {
  // Prefer the exact saved entry; older configs may retain different padding.
  const exact = schedules.indexOf(expr);
  if (exact >= 0) return exact;
  const normalized = trimCronPadding(expr);
  return schedules.findIndex((entry) => typeof entry === "string" && trimCronPadding(entry) === normalized);
}

export function validateCronExpr(expr: string): boolean {
  if (UNSAFE_SCHEDULE_RE.test(expr)) return false;
  return CRON_RE.test(trimCronPadding(expr));
}

// Read the five schedule fields and the single launcher word emitted by either plugin.
// A quoted launcher can contain an apostrophe escaped by shellQuote or Python's shlex.quote.
const CRON_JOB = /^[ \t]*(?:[^\s#=]+[ \t]+){5}('(?:[^']|'\\''|'"'"')*'|[\w@%+=:,./-]+) /;

function shellQuote(s: string): string {
  return "'" + s.replace(/'/g, "'\\''") + "'";
}

function resolveCronBinary(): string | null {
  // Mirror execFile's Unix PATH search so cron's restricted PATH cannot change the target.
  for (const directory of (process.env.PATH ?? "/usr/bin:/bin").split(delimiter)) {
    const absoluteDirectory = isAbsolute(directory)
      ? directory
      : `${process.cwd()}${directory ? `/${directory}` : ""}`;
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

async function withLock(fn: () => Promise<boolean>): Promise<boolean> {
  const maxWait = 5000;
  const interval = 50;
  let waited = 0;
  let acquired = false;
  while (!acquired) {
    try {
      mkdirSync(LOCK_DIR);
      acquired = true;
    } catch (error) {
      // A read-modify-write without ownership can overwrite another caller.
      if (
        (error as NodeJS.ErrnoException).code !== "EEXIST" ||
        waited >= maxWait
      ) {
        return false;
      }
      await new Promise((r) => setTimeout(r, interval));
      waited += interval;
    }
  }
  try {
    return await fn();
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

async function readCrontab(): Promise<string[] | null> {
  const result = await runCrontab(["-l"], { timeout: 10_000 });
  if (result.exitCode !== 0) {
    if (result.exitCode === 1 && result.stderr.includes("no crontab for")) {
      return [];
    }
    return null;
  }
  return result.stdout.split("\n").filter((l: string) => l !== "");
}

async function writeCrontab(lines: string[]): Promise<boolean> {
  let content = lines.join("\n");
  if (content && !content.endsWith("\n")) content += "\n";
  const result = await runCrontab(["-"], { input: content, timeout: 10_000 });
  return result.exitCode === 0;
}

function matchesWorkspace(line: string, workspace: string): boolean {
  const job = CRON_JOB.exec(line);
  if (!job) return false;
  const launcher = job[1].replace(/^'|'$/g, "");
  if (launcher !== "ws-ckpt" && !(launcher.startsWith("/") && launcher.endsWith("/ws-ckpt"))) {
    return false;
  }
  // The original plugin used -i for the generated snapshot ID.
  const args = line.slice(job[0].length);
  return args === snapshotArgs(workspace, "-s") || args === snapshotArgs(workspace, "-i");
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

  const result = [...current];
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
      return { schedules: normalizedList };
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
  static async sync(workspace: string, schedules: string[]): Promise<boolean> {
    return queueUpdate(() => this.syncOnce(workspace, schedules));
  }

  private static async syncOnce(workspace: string, schedules: string[]): Promise<boolean> {
    return withLock(async () => {
      // Fail closed: never touch the crontab when an interpolated value
      // could split a line or inject stdin via % (see buildCronLine).
      if (
        LINE_BREAK_RE.test(workspace) ||
        schedules.some((s) => UNSAFE_SCHEDULE_RE.test(s))
      ) {
        return false;
      }
      // A backslash before % cannot reach the job intact, so refuse to
      // install new lines for it; removal (empty schedules) still drops
      // entries the exact ownership match recognizes.
      if (schedules.length > 0 && UNSAFE_WORKSPACE_RE.test(workspace)) {
        return false;
      }
      const binary = schedules.length > 0 ? resolveCronBinary() : "";
      if (binary === null) return false;
      const lines = await readCrontab();
      if (lines === null) return false;
      const kept = lines.filter((l) => !matchesWorkspace(l, workspace));
      for (const s of schedules) {
        kept.push(buildCronLine(workspace, s, binary));
      }
      return writeCrontab(kept);
    });
  }

  static async remove(workspace: string): Promise<boolean> {
    return CrontabManager.sync(workspace, []);
  }

  static async syncWithRetry(workspace: string, schedules: string[], retries = SYNC_RETRIES): Promise<boolean> {
    return queueUpdate(() => this.retrySync(workspace, schedules, retries));
  }

  private static async retrySync(workspace: string, schedules: string[], retries: number): Promise<boolean> {
    for (let i = 0; i < retries; i++) {
      if (await this.syncOnce(workspace, schedules)) return true;
    }
    return false;
  }

  static async removeWithRetry(workspace: string, retries = SYNC_RETRIES): Promise<boolean> {
    return CrontabManager.syncWithRetry(workspace, [], retries);
  }

  static async migrate(
    oldWorkspace: string,
    newWorkspace: string,
    schedules: string[],
  ): Promise<string[]> {
    return queueUpdate(async () => {
      const warnings: string[] = [];
      if (oldWorkspace && oldWorkspace !== newWorkspace) {
        if (!(await this.retrySync(oldWorkspace, [], SYNC_RETRIES))) {
          warnings.push(
            `WARNING: Failed to remove cron entries for old workspace ${oldWorkspace}. ` +
            `Run \`crontab -e\` to manually remove lines containing -w '${oldWorkspace}'.`
          );
        }
      }
      if (schedules.length > 0) {
        if (!(await this.retrySync(newWorkspace, schedules, SYNC_RETRIES))) {
          warnings.push(
            `WARNING: Failed to install cron entries for ${newWorkspace}. ` +
            `Cron snapshots will not run until next session start or manual retry.`
          );
        }
      }
      return warnings;
    });
  }

  static async listInstalled(workspace: string): Promise<string[]> {
    const lines = await readCrontab();
    if (lines === null) return [];
    const result: string[] = [];
    for (const line of lines) {
      if (!matchesWorkspace(line, workspace)) continue;
      const parts = line.split(/\s+/);
      if (parts.length >= 5) result.push(parts.slice(0, 5).join(" "));
    }
    return result;
  }
}
