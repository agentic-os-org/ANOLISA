import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PluginConfigManager } from "../config.js";
import { CrontabManager } from "../cron.js";
import { registerHooks } from "../hooks.js";
import { pluginState } from "../state.js";
import type { OpenClawPluginApi } from "../../types-shim.js";
import type { PluginConfig } from "../types.js";

describe("OpenClaw cron schedule reconciliation", () => {
  let originalResolvedConfig: typeof pluginState.resolvedConfig;

  beforeEach(() => {
    originalResolvedConfig = pluginState.resolvedConfig;
  });

  afterEach(() => {
    vi.restoreAllMocks();
    pluginState.resolvedConfig = originalResolvedConfig;
  });

  function sessionStart(config: PluginConfig): Promise<unknown> {
    const hooks = new Map<string, (...args: unknown[]) => unknown>();
    const api = {
      on: (name: string, handler: (...args: unknown[]) => unknown) => {
        hooks.set(name, handler);
      },
    } as unknown as OpenClawPluginApi;
    pluginState.resolvedConfig = config;
    registerHooks(api, config);
    return Promise.resolve(hooks.get("session_start")!({}));
  }

  it("reconciles an empty schedule list without success noise", async () => {
    const logSpy = vi.spyOn(console, "log").mockImplementation(() => {});
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    const syncSpy = vi.spyOn(CrontabManager, "syncWithRetry").mockResolvedValue(true);

    await sessionStart({
      workspace: "/ws",
      autoCheckpoint: false,
      cronSchedules: [],
    });

    expect(syncSpy).toHaveBeenCalledTimes(1);
    expect(syncSpy).toHaveBeenCalledWith(
      "/ws",
      [],
      undefined,
      expect.objectContaining({
        suppressLockWarning: true,
        diagnostics: expect.any(Object),
      }),
    );
    expect(logSpy).not.toHaveBeenCalled();
    expect(warnSpy).not.toHaveBeenCalled();
  });

  it("syncs non-empty schedules once and logs the installed count", async () => {
    const logSpy = vi.spyOn(console, "log").mockImplementation(() => {});
    const syncSpy = vi.spyOn(CrontabManager, "syncWithRetry").mockResolvedValue(true);
    const schedules = ["0 * * * *", "15 4 * * *"];

    await sessionStart({
      workspace: "/ws",
      autoCheckpoint: false,
      cronSchedules: schedules,
    });

    expect(syncSpy).toHaveBeenCalledTimes(1);
    expect(syncSpy).toHaveBeenCalledWith(
      "/ws",
      schedules,
      undefined,
      expect.objectContaining({
        suppressLockWarning: true,
        diagnostics: expect.any(Object),
      }),
    );
    expect(logSpy).toHaveBeenCalledWith("[ws-ckpt] Cron synced: 2 schedule(s)");
  });

  it("does not touch the crontab without a configured workspace", async () => {
    const syncSpy = vi.spyOn(CrontabManager, "syncWithRetry").mockResolvedValue(true);

    await sessionStart({
      workspace: "",
      autoCheckpoint: false,
      cronSchedules: [],
    });

    expect(syncSpy).not.toHaveBeenCalled();
  });

  it("reports a stale-entry removal failure for empty schedules", async () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.spyOn(CrontabManager, "syncWithRetry").mockResolvedValue(false);

    await sessionStart({
      workspace: "/ws",
      autoCheckpoint: false,
      cronSchedules: [],
    });

    expect(warnSpy).toHaveBeenCalledTimes(1);
    expect(warnSpy).toHaveBeenCalledWith(
      "[ws-ckpt] Failed to remove stale cron entries after 3 attempts",
    );
  });

  it("warns about possibly active stale jobs when all configured schedules are invalid", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

    const manager = new PluginConfigManager({
      cronSchedules: ["0 * * * *\n", "bad"],
    });

    expect(manager.getConfig().cronSchedules).toEqual([]);
    const messages = warnSpy.mock.calls.map((call) => String(call[0]));
    expect(messages.some((message) => message.includes("Ignoring invalid cron expression"))).toBe(true);
    expect(messages.some((message) => message.includes("No valid cron schedules remain"))).toBe(true);
  });

  it("does not warn about stale jobs when a valid schedule remains", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

    const manager = new PluginConfigManager({
      cronSchedules: ["0 * * * *", "bad"],
    });

    expect(manager.getConfig().cronSchedules).toEqual(["0 * * * *"]);
    const messages = warnSpy.mock.calls.map((call) => String(call[0]));
    expect(messages.some((message) => message.includes("Ignoring invalid cron expression"))).toBe(true);
    expect(messages.some((message) => message.includes("No valid cron schedules remain"))).toBe(false);
  });
});
