import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import type { PluginConfig } from "./types.js";

type PersistableKeys = Pick<PluginConfig, "autoCheckpoint" | "workspace" | "cronSchedules">;

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function parseJsonObject(raw: string): Record<string, unknown> | null {
  const cleaned = raw.startsWith("\uFEFF") ? raw.slice(1) : raw;
  const parsed: unknown = JSON.parse(cleaned);
  return typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)
    ? (parsed as Record<string, unknown>)
    : null;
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
    const parsed = parseJsonObject(raw);
    if (!parsed) return {};
    const result: Partial<PluginConfig> = {};
    if (typeof parsed.autoCheckpoint === "boolean") result.autoCheckpoint = parsed.autoCheckpoint;
    if (typeof parsed.workspace === "string") result.workspace = parsed.workspace;
    if (Array.isArray(parsed.cronSchedules)) {
      result.cronSchedules = parsed.cronSchedules.filter((e: unknown) => typeof e === "string");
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
      existing = parseJsonObject(raw) ?? {};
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
