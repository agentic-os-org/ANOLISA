import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

vi.mock("fs", async (importOriginal) => {
  const actual = await importOriginal<typeof import("fs")>();
  return {
    ...actual,
    mkdirSync: vi.fn(),
    rmdirSync: vi.fn(),
    accessSync: vi.fn(),
    statSync: vi.fn(),
    lstatSync: vi.fn(),
  };
});

vi.mock("../commands.js", () => ({
  runCrontab: vi.fn(),
  CommandExecutor: class {
    async resolveWorkspacePath(workspace: string): Promise<string> {
      return workspace;
    }
  },
}));

vi.mock("../persist.js", () => ({
  persistConfig: vi.fn(() => ""),
  loadPersistedConfig: vi.fn(() => ({})),
}));

import { accessSync, lstatSync, mkdirSync, rmdirSync, statSync } from "fs";
import { runCrontab } from "../commands.js";
import { LOCK_DIR, STALE_CRON_WARNING } from "../cron.js";
import { handleConfig } from "../handlers.js";
import { registerHooks } from "../hooks.js";
import { pluginState } from "../state.js";
import type { OpenClawPluginApi } from "../../types-shim.js";
import type { PluginConfig } from "../types.js";

const mockMkdirSync = vi.mocked(mkdirSync);
const mockRmdirSync = vi.mocked(rmdirSync);
const mockAccessSync = vi.mocked(accessSync);
const mockStatSync = vi.mocked(statSync);
const mockLstatSync = vi.mocked(lstatSync);
const mockRunCrontab = vi.mocked(runCrontab);

describe("OpenClaw cron lock diagnostics surfaced through handlers and hooks", () => {
  let origManager: typeof pluginState.manager;
  let origReady: typeof pluginState.environmentReady;
  let origConfig: typeof pluginState.resolvedConfig;
  let origRegistrationSetup: typeof pluginState.registrationSetup;
  let origWorkspaceSetup: typeof pluginState.workspaceSetup;

  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubEnv("PATH", "/usr/bin:/bin");
    mockMkdirSync.mockImplementation(() => undefined);
    mockAccessSync.mockImplementation(() => undefined);
    mockStatSync.mockReturnValue({ isFile: () => true } as ReturnType<typeof statSync>);
    mockLstatSync.mockImplementation(() => {
      throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
    });
    mockRunCrontab.mockResolvedValue({ exitCode: 0, stdout: "", stderr: "" });

    origManager = pluginState.manager;
    origReady = pluginState.environmentReady;
    origConfig = pluginState.resolvedConfig;
    origRegistrationSetup = pluginState.registrationSetup;
    origWorkspaceSetup = pluginState.workspaceSetup;

    pluginState.manager = {
      ensureWorkspace: vi.fn(async () => true),
      getWorkspacePath: vi.fn(() => "/ws"),
    } as any;
    pluginState.environmentReady = true;
    pluginState.registrationSetup = null;
    pluginState.workspaceSetup = null;
    pluginState.resolvedConfig = {
      workspace: "/ws",
      autoCheckpoint: false,
      cronSchedules: [],
    };
  });

  afterEach(() => {
    pluginState.manager = origManager;
    pluginState.environmentReady = origReady;
    pluginState.resolvedConfig = origConfig;
    pluginState.registrationSetup = origRegistrationSetup;
    pluginState.workspaceSetup = origWorkspaceSetup;
    vi.unstubAllEnvs();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  describe("handleConfig (tool output)", () => {
    it("surfaces lock timeout diagnostic with full lockdir path and rmdir recovery on cronSchedules update", async () => {
      vi.useFakeTimers();
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("EEXIST"), { code: "EEXIST" });
      });

      const pending = handleConfig("update", "cronSchedules", 'add "0 * * * *"');
      await vi.advanceTimersByTimeAsync(5100);
      const r = await pending;

      expect(r.isError).toBe(false);
      expect(r.text).toContain("WARNING: Failed to sync crontab due to cron lock failure:");
      expect(r.text).toContain("Timed out acquiring cron lock directory");
      expect(r.text).toContain(LOCK_DIR);
      expect(r.text).toContain("Confirm no live holder process is running");
      expect(r.text).toContain(`\`rmdir ${LOCK_DIR}\``);
      expect(r.text).not.toContain("after 3 attempts");
      expect(r.text).not.toContain("manual retry");
      expect(mockRunCrontab).not.toHaveBeenCalled();
      expect(mockRmdirSync).not.toHaveBeenCalled();
      warnSpy.mockRestore();
    });

    it("surfaces non-contention OS error detail and recovery on cronSchedules update", async () => {
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("read-only file system"), { code: "EROFS" });
      });

      const r = await handleConfig("update", "cronSchedules", 'add "0 * * * *"');

      expect(r.isError).toBe(false);
      expect(r.text).toContain("WARNING: Failed to sync crontab due to cron lock failure:");
      expect(r.text).toContain(LOCK_DIR);
      expect(r.text).toContain("EROFS: read-only file system");
      expect(r.text).toContain("confirming no live holder process is running");
      expect(r.text).toContain(`\`rmdir ${LOCK_DIR}\``);
      expect(r.text).not.toContain("after 3 attempts");
      expect(mockMkdirSync).toHaveBeenCalledTimes(1);
      expect(mockRunCrontab).not.toHaveBeenCalled();
      warnSpy.mockRestore();
    });

    it("keeps the lock diagnostic and warns that removal will not be retried", async () => {
      vi.spyOn(console, "warn").mockImplementation(() => {});
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("read-only file system"), { code: "EROFS" });
      });

      const r = await handleConfig("update", "cronSchedules", "set []");

      expect(r.text).toContain("EROFS: read-only file system");
      expect(r.text).toContain("cron jobs may still be active");
      expect(r.text).toContain("does not retry removal");
      expect(mockRunCrontab).not.toHaveBeenCalled();
    });

    it("keeps crontab-command failure warning distinct from lock failure on cronSchedules update", async () => {
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      mockRunCrontab.mockResolvedValue({ exitCode: 2, stdout: "", stderr: "crontab error" });

      const r = await handleConfig("update", "cronSchedules", 'add "0 * * * *"');

      expect(r.isError).toBe(false);
      expect(r.text).toContain("WARNING: Failed to sync crontab after 3 attempts.");
      expect(r.text).toContain("manual retry");
      expect(r.text).not.toContain(LOCK_DIR);
      expect(r.text).not.toContain("rmdir");
      expect(warnSpy).not.toHaveBeenCalled();
      warnSpy.mockRestore();
    });

    it("surfaces migrate() lock timeout warning in tool output on workspace update", async () => {
      vi.useFakeTimers();
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      pluginState.resolvedConfig!.workspace = "/old";
      pluginState.resolvedConfig!.cronSchedules = ["0 * * * *"];
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("EEXIST"), { code: "EEXIST" });
      });

      const pending = handleConfig("update", "workspace", "/new");
      await vi.advanceTimersByTimeAsync(10_500);
      const r = await pending;

      expect(r.isError).toBe(false);
      expect(r.text).toContain("Failed to remove cron entries for old workspace /old");
      expect(r.text).toContain(STALE_CRON_WARNING);
      expect(r.text).toContain("Failed to install cron entries for /new");
      expect(r.text).toContain(LOCK_DIR);
      expect(r.text).toContain(`\`rmdir ${LOCK_DIR}\``);
      expect(r.text).not.toContain("crontab -e");
      expect(r.text).not.toContain("manual retry");
      warnSpy.mockRestore();
    });
  });

  describe("session_start hook (console.warn)", () => {
    function setupSessionStart(config: PluginConfig): () => Promise<void> {
      const hooks = new Map<string, (...args: unknown[]) => unknown>();
      const api = {
        on: (name: string, handler: (...args: unknown[]) => unknown) => {
          hooks.set(name, handler);
        },
      } as unknown as OpenClawPluginApi;
      pluginState.resolvedConfig = config;
      registerHooks(api, config);
      return async () => {
        await hooks.get("session_start")!({});
      };
    }

    it("logs lock timeout diagnostic once with lockdir path and rmdir recovery", async () => {
      vi.useFakeTimers();
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("EEXIST"), { code: "EEXIST" });
      });

      const runSessionStart = setupSessionStart({
        workspace: "/ws",
        autoCheckpoint: false,
        cronSchedules: ["0 * * * *"],
      });
      const pending = runSessionStart();
      await vi.advanceTimersByTimeAsync(5100);
      await pending;

      expect(warnSpy).toHaveBeenCalledTimes(1);
      const msg = String(warnSpy.mock.calls[0][0]);
      expect(msg).toContain("[ws-ckpt] Cron sync failed due to cron lock failure:");
      expect(msg).toContain("Timed out acquiring cron lock directory");
      expect(msg).toContain(LOCK_DIR);
      expect(msg).toContain("Confirm no live holder process is running");
      expect(msg).toContain(`\`rmdir ${LOCK_DIR}\``);
      expect(msg).toContain(STALE_CRON_WARNING);
      expect(msg).not.toContain("after 3 attempts");
      expect(mockRunCrontab).not.toHaveBeenCalled();
      expect(mockRmdirSync).not.toHaveBeenCalled();
    });

    it("logs non-contention OS error diagnostic once with lockdir path, error detail, and rmdir recovery", async () => {
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      mockMkdirSync.mockImplementation(() => {
        throw Object.assign(new Error("permission denied"), { code: "EACCES" });
      });

      const runSessionStart = setupSessionStart({
        workspace: "/ws",
        autoCheckpoint: false,
        cronSchedules: ["0 * * * *"],
      });
      await runSessionStart();

      expect(warnSpy).toHaveBeenCalledTimes(1);
      const msg = String(warnSpy.mock.calls[0][0]);
      expect(msg).toContain("[ws-ckpt] Cron sync failed due to cron lock failure:");
      expect(msg).toContain(LOCK_DIR);
      expect(msg).toContain("EACCES: permission denied");
      expect(msg).toContain("confirming no live holder process is running");
      expect(msg).toContain(`\`rmdir ${LOCK_DIR}\``);
      expect(msg).toContain(STALE_CRON_WARNING);
      expect(msg).not.toContain("after 3 attempts");
      expect(mockMkdirSync).toHaveBeenCalledTimes(1);
      expect(mockRunCrontab).not.toHaveBeenCalled();
    });

    it("keeps crontab-command failure console.warn distinct from lock failure", async () => {
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      mockRunCrontab.mockResolvedValue({ exitCode: 2, stdout: "", stderr: "crontab error" });

      const runSessionStart = setupSessionStart({
        workspace: "/ws",
        autoCheckpoint: false,
        cronSchedules: ["0 * * * *"],
      });
      await runSessionStart();

      expect(warnSpy).toHaveBeenCalledTimes(1);
      const msg = String(warnSpy.mock.calls[0][0]);
      expect(msg).toBe(`[ws-ckpt] Cron sync failed after 3 attempts. ${STALE_CRON_WARNING}`);
      expect(msg).not.toContain(LOCK_DIR);
      expect(msg).not.toContain("rmdir");
    });

    it("warns that stale jobs may remain when the session-start sync throws", async () => {
      const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
      mockRunCrontab.mockRejectedValue(new Error("crontab exploded"));

      const runSessionStart = setupSessionStart({
        workspace: "/ws",
        autoCheckpoint: false,
        cronSchedules: ["0 * * * *"],
      });
      await runSessionStart();

      expect(warnSpy).toHaveBeenCalledTimes(1);
      const msg = String(warnSpy.mock.calls[0][0]);
      expect(msg).toBe(`[ws-ckpt] Cron sync error: crontab exploded. ${STALE_CRON_WARNING}`);
    });
  });
});
