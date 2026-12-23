import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { STALE_CRON_WARNING } from "./config.js";
import { trimCronPadding } from "./cron.js";
import type { PluginConfig } from "./types.js";

type PersistableKeys = Pick<PluginConfig, "autoCheckpoint" | "workspace" | "cronSchedules">;

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function resolveConfigPath(): string {
  const stateDir =
    process.env.OPENCLAW_STATE_DIR?.trim() ||
    path.join(os.homedir(), ".openclaw");
  return path.join(stateDir, "ws-ckpt.json");
}

export function loadPersistedConfig(): Partial<PluginConfig> {
  try {
    const p = resolveConfigPath();
    if (!fs.existsSync(p)) return {};
    const raw = fs.readFileSync(p, "utf-8");
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const result: Partial<PluginConfig> = {};
    if (typeof parsed.autoCheckpoint === "boolean") result.autoCheckpoint = parsed.autoCheckpoint;
    if (typeof parsed.workspace === "string") result.workspace = parsed.workspace;
    if (Array.isArray(parsed.cronSchedules)) {
      const strings: string[] = [];
      const skipped: unknown[] = [];
      for (const entry of parsed.cronSchedules) {
        if (typeof entry === "string") {
          strings.push(entry);
        } else if (entry !== null && entry !== undefined) {
          skipped.push(entry);
        }
      }
      if (skipped.length > 0) {
        // The config manager handles any nonblank expressions that survive filtering.
        const warning = strings.every((s) => !trimCronPadding(s)) ? ` ${STALE_CRON_WARNING}` : "";
        console.warn(`[ws-ckpt] Ignoring invalid cron expression(s) in ${p}: ${JSON.stringify(skipped)}${warning}`);
      }
      result.cronSchedules = strings;
    } else if (parsed.cronSchedules !== undefined) {
      const actualType = parsed.cronSchedules === null ? "null" : typeof parsed.cronSchedules;
      console.warn(`[ws-ckpt] Ignoring non-array cronSchedules in ${p} (got ${actualType}). ${STALE_CRON_WARNING}`);
    }
    return result;
  } catch {
    return {};
  }
}

export function persistConfig(partial: Partial<PersistableKeys>): string {
  try {
    const configPath = resolveConfigPath();
    let raw = "{}";
    try {
      raw = fs.readFileSync(configPath, "utf-8");
    } catch (err) {
      if ((err as NodeJS.ErrnoException | undefined)?.code !== "ENOENT") throw err;
    }

    let existing: Record<string, unknown> = {};
    try {
      const parsed = JSON.parse(raw);
      if (typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)) {
        existing = parsed;
      }
    } catch (err) {
      if (!(err instanceof SyntaxError)) throw err;
    }
    Object.assign(existing, partial);
    const dir = path.dirname(configPath);
    fs.mkdirSync(dir, { recursive: true });
    const tmpPath = `${configPath}.tmp.${process.pid}`;
    try {
      fs.writeFileSync(tmpPath, JSON.stringify(existing, null, 2) + "\n", {
        encoding: "utf-8",
        mode: 0o600,
      });
      fs.renameSync(tmpPath, configPath);
    } catch (writeError) {
      // A failed write or rename may leave a partial file behind.
      try {
        fs.rmSync(tmpPath, { force: true });
      } catch (cleanupError) {
        return `${errorMessage(writeError)} (temporary file cleanup failed: ${errorMessage(cleanupError)})`;
      }
      throw writeError;
    }
    return "";
  } catch (err) {
    return errorMessage(err);
  }
}
