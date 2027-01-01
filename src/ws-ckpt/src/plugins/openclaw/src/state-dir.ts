import os from "node:os";
import path from "node:path";

function trimmedEnv(name: string): string {
  return process.env[name]?.trim() || "";
}

/**
 * Resolve the active OpenClaw state directory.
 *
 * Inside the OpenClaw runtime, OPENCLAW_STATE_DIR overrides the state
 * directory directly; otherwise OPENCLAW_HOME overrides the effective home
 * directory and the state dir is <effective-home>/.openclaw.
 */
export function resolveOpenClawStateDir(): string {
  const stateDir = trimmedEnv("OPENCLAW_STATE_DIR");
  if (stateDir) return stateDir;
  const homeDir = trimmedEnv("OPENCLAW_HOME") || os.homedir();
  return path.join(homeDir, ".openclaw");
}
