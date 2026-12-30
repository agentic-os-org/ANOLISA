import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { resolveOpenClawStateDir } from "../state-dir.js";

const ENV_KEYS = [
  "OPENCLAW_STATE_DIR",
  "OPENCLAW_HOME",
  "OPENCLAW_CONFIG_PATH",
] as const;

describe("OpenClaw state directory", () => {
  let originalEnv: NodeJS.ProcessEnv;

  beforeEach(() => {
    vi.resetModules();
    originalEnv = { ...process.env };
    for (const key of ENV_KEYS) delete process.env[key];
  });

  afterEach(() => {
    process.env = originalEnv;
    vi.restoreAllMocks();
  });

  it("prefers OPENCLAW_STATE_DIR, then OPENCLAW_HOME, then ~/.openclaw", () => {
    process.env.OPENCLAW_STATE_DIR = "  /state/dir  ";
    process.env.OPENCLAW_HOME = "/home/dir";
    expect(resolveOpenClawStateDir()).toBe("/state/dir");

    process.env.OPENCLAW_STATE_DIR = "   ";
    expect(resolveOpenClawStateDir()).toBe(path.join("/home/dir", ".openclaw"));

    delete process.env.OPENCLAW_HOME;
    expect(resolveOpenClawStateDir()).toBe(path.join(os.homedir(), ".openclaw"));
  });

  it("derives DEFAULT_CONFIG.workspace lazily from the active state dir", async () => {
    process.env.OPENCLAW_STATE_DIR = "/srv/openclaw-state";
    const config = await import("../config.js");

    expect(config.DEFAULT_CONFIG.workspace).toBe(path.join("/srv/openclaw-state", "workspace"));
    expect(new config.PluginConfigManager().getConfig().workspace).toBe(
      path.join("/srv/openclaw-state", "workspace"),
    );

    process.env.OPENCLAW_STATE_DIR = "";
    process.env.OPENCLAW_HOME = "/srv/openclaw-home";
    expect(config.DEFAULT_CONFIG.workspace).toBe(
      path.join("/srv/openclaw-home", ".openclaw", "workspace"),
    );
    expect(new config.PluginConfigManager().getConfig().workspace).toBe(
      path.join("/srv/openclaw-home", ".openclaw", "workspace"),
    );
  });

  it("loads and persists ws-ckpt.json under OPENCLAW_HOME/.openclaw", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "ws-ckpt-state-home-"));
    try {
      process.env.OPENCLAW_STATE_DIR = "";
      process.env.OPENCLAW_HOME = tmpDir;
      const persist = await import("../persist.js");

      expect(persist.persistConfig({ autoCheckpoint: true })).toBe("");
      const stateDir = path.join(tmpDir, ".openclaw");
      expect(fs.existsSync(path.join(stateDir, "ws-ckpt.json"))).toBe(true);
      expect(persist.loadPersistedConfig()).toEqual({ autoCheckpoint: true });
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("checks the allowlist in OPENCLAW_HOME/.openclaw/openclaw.json", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "ws-ckpt-state-allowlist-"));
    try {
      process.env.OPENCLAW_STATE_DIR = "";
      process.env.OPENCLAW_HOME = tmpDir;
      process.env.OPENCLAW_CONFIG_PATH = "";
      const mod = await import("../whitelist.js");
      const stateDir = path.join(tmpDir, ".openclaw");
      fs.mkdirSync(stateDir, { recursive: true });
      fs.writeFileSync(
        path.join(stateDir, "openclaw.json"),
        JSON.stringify({ tools: { alsoAllow: [...mod.WS_CKPT_TOOL_NAMES] } }),
      );
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

      mod.ensureToolsAllowlist({ config: {} } as any);

      expect(warnSpy).not.toHaveBeenCalled();
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});
