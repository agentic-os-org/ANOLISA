import { accessSync, constants, mkdirSync, rmdirSync, statSync } from "fs";
import { tmpdir } from "os";
import { delimiter, isAbsolute, join } from "path";
import { runCrontab } from "./commands.js";

const CRON_RE = /^\S+\s+\S+\s+\S+\s+\S+\s+\S+$/;
const LINE_BREAK_RE = /[\n\r]/;
const LOCK_DIR = join(tmpdir(), "ws-ckpt-cron.lock");
const OPENCLAW_CRON_TAG = "# ws-ckpt:openclaw";
const CHECKPOINT_CRON_PREFIX =
  /^([^\s#]\S*(?:[ \t]+\S+){4})[ \t]+(?:'(?:[^']|'\\'')*\/ws-ckpt'|(?:[^\s'"]*\/)?ws-ckpt)[ \t]+checkpoint[ \t]+-w[ \t]+('(?:[^']|'\\'')*'|[^\s'"]+)(?=[ \t]|$)/;
const SCHEDULED_CHECKPOINT_ARGS = ' "cron-$(date +\\%s)" -m "scheduled snapshot"' +
  ` --metadata '{"auto":true,"type":"cron"}' >/dev/null 2>&1`;
const MARKED_CHECKPOINT_ARGS = `${SCHEDULED_CHECKPOINT_ARGS} ${OPENCLAW_CRON_TAG}`;

interface CronSyncResult {
  synced: boolean;
  unmarkedWarning?: string;
}

export function validateCronExpr(expr: string): boolean {
  return CRON_RE.test(expr.trim());
}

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

function buildCronLine(workspace: string, schedule: string, binary: string): string {
  return `${schedule.trim()} ${shellQuote(binary)} checkpoint -w ${shellQuote(workspace)} -s${SCHEDULED_CHECKPOINT_ARGS}`;
}

async function withLock<T>(fn: () => Promise<T>): Promise<T | null> {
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
        return null;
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

function checkpointJob(line: string, workspace: string): { schedule: string; owned: boolean } | null {
  const entry = line.trim();
  const match = CHECKPOINT_CRON_PREFIX.exec(entry);
  if (!match) return null;
  const selector = match[2];
  const expected = selector.startsWith("'") ? shellQuote(workspace) : workspace;
  if (selector !== expected) return null;
  // Treat the tag as ownership only after a generated command, including the old -i form.
  const args = entry.slice(match[0].length);
  return {
    schedule: match[1].split(/\s+/).join(" "),
    owned: args === ` -s${MARKED_CHECKPOINT_ARGS}` || args === ` -i${MARKED_CHECKPOINT_ARGS}`,
  };
}

export type ParseResult = { schedules: string[] } | { error: string };

export function parseSchedulesUpdate(value: string, current: string[]): ParseResult {
  const spaceIdx = value.indexOf(" ");
  const subAction = (spaceIdx >= 0 ? value.slice(0, spaceIdx) : value).toLowerCase();
  let subVal = spaceIdx >= 0 ? value.slice(spaceIdx + 1).trim() : "";
  if (subVal.length >= 2 && subVal[0] === subVal[subVal.length - 1] && (subVal[0] === '"' || subVal[0] === "'")) {
    subVal = subVal.slice(1, -1);
  }

  const result = [...current];
  if (subAction === "add") {
    if (!subVal) return { error: "add requires a cron expression" };
    if (!validateCronExpr(subVal)) {
      return { error: `Invalid cron expression: "${subVal}". Expected 5 fields, e.g. "0 * * * *"` };
    }
    if (!result.includes(subVal)) result.push(subVal);
  } else if (subAction === "remove") {
    if (!subVal) return { error: "remove requires a cron expression" };
    const idx = result.indexOf(subVal);
    if (idx < 0) return { error: `"${subVal}" not found in current schedules` };
    result.splice(idx, 1);
  } else if (subAction === "set") {
    try {
      const parsed = JSON.parse(subVal);
      if (!Array.isArray(parsed)) throw new Error("not an array");
      for (const e of parsed) {
        if (!validateCronExpr(String(e))) {
          return { error: `Invalid cron expression in array: "${e}"` };
        }
      }
      return { schedules: parsed.map(String) };
    } catch {
      return { error: "set requires a JSON array, e.g. '[\"0 * * * *\"]'" };
    }
  } else {
    return { error: `Unknown cronSchedules sub-action: ${subAction}. Use: add "EXPR", remove "EXPR", or set '["EXPR"]'` };
  }
  return { schedules: result };
}

async function syncDetailed(workspace: string, schedules: string[]): Promise<CronSyncResult> {
  const result = await withLock(async () => {
    // Fail closed: never touch the crontab when an interpolated value
    // could split a line (see buildCronLine).
    if (LINE_BREAK_RE.test(workspace) || schedules.some((s) => LINE_BREAK_RE.test(s))) {
      return null;
    }
    const binary = schedules.length > 0 ? resolveCronBinary() : "";
    if (binary === null) return null;
    const lines = await readCrontab();
    if (lines === null) return null;
    // Older OpenClaw, other plugins, and manually configured jobs can use the same command.
    let hasUnmarkedJobs = false;
    const kept: string[] = [];
    for (const line of lines) {
      const job = checkpointJob(line, workspace);
      if (job?.owned) continue;
      if (job) hasUnmarkedJobs = true;
      kept.push(line);
    }
    const existing = new Set(kept.map((line) => line.trim()));
    for (const s of schedules) {
      const line = buildCronLine(workspace, s, binary);
      // An identical unmarked job may belong to another caller. Keep it without adding a duplicate.
      if (!existing.has(line)) kept.push(`${line} ${OPENCLAW_CRON_TAG}`);
    }
    const synced = await writeCrontab(kept);
    const unmarkedWarning = hasUnmarkedJobs
      ? `WARNING: Unmarked ws-ckpt checkpoint jobs for ${JSON.stringify(workspace)} remain in crontab and may still run. ` +
        "They may be from an older OpenClaw version or configured separately. " +
        "Review them with `crontab -e` and remove only jobs you intend to stop."
      : undefined;
    return { synced, unmarkedWarning };
  });
  return result ?? { synced: false };
}

export async function syncWithRetryDetailed(workspace: string, schedules: string[], retries = 3): Promise<CronSyncResult> {
  let result: CronSyncResult = { synced: false };
  for (let i = 0; i < retries; i++) {
    result = await syncDetailed(workspace, schedules);
    if (result.synced) break;
  }
  return result;
}

export class CrontabManager {
  private static pendingUpdate = Promise.resolve();

  /** Apply plugin configuration changes in order, including multi-step migrations. */
  static enqueueUpdate<T>(update: () => Promise<T>): Promise<T> {
    const result = CrontabManager.pendingUpdate.then(update);
    CrontabManager.pendingUpdate = result.then(() => undefined, () => undefined);
    return result;
  }

  static async sync(workspace: string, schedules: string[]): Promise<boolean> {
    return (await syncDetailed(workspace, schedules)).synced;
  }

  static async remove(workspace: string): Promise<boolean> {
    return CrontabManager.sync(workspace, []);
  }

  static async syncWithRetry(workspace: string, schedules: string[], retries = 3): Promise<boolean> {
    return (await syncWithRetryDetailed(workspace, schedules, retries)).synced;
  }

  static async removeWithRetry(workspace: string, retries = 3): Promise<boolean> {
    return CrontabManager.syncWithRetry(workspace, [], retries);
  }

  static async migrate(
    oldWorkspace: string,
    newWorkspace: string,
    schedules: string[],
  ): Promise<string[]> {
    const warnings: string[] = [];
    if (oldWorkspace && oldWorkspace !== newWorkspace) {
      const result = await syncWithRetryDetailed(oldWorkspace, []);
      if (result.unmarkedWarning) warnings.push(result.unmarkedWarning);
      if (!result.synced) {
        warnings.push(
          `WARNING: Failed to remove OpenClaw cron entries for old workspace ${oldWorkspace}. ` +
          `Run \`crontab -e\` to remove only entries tagged ${OPENCLAW_CRON_TAG} for that workspace.`
        );
      }
    }
    if (newWorkspace) {
      const result = await syncWithRetryDetailed(newWorkspace, schedules);
      if (result.unmarkedWarning) warnings.push(result.unmarkedWarning);
      if (!result.synced) {
        warnings.push(schedules.length > 0
          ? `WARNING: Failed to install OpenClaw cron entries for ${newWorkspace}. ` +
            "Retry from the next session start or update the schedule again."
          : `WARNING: Failed to clear OpenClaw cron entries for ${newWorkspace}. Previous jobs may still run.`);
      }
    }
    return warnings;
  }

  static async listInstalled(workspace: string): Promise<string[]> {
    const lines = await readCrontab();
    if (lines === null) return [];
    const result: string[] = [];
    for (const line of lines) {
      const job = checkpointJob(line, workspace);
      if (job?.owned) result.push(job.schedule);
    }
    return result;
  }
}
