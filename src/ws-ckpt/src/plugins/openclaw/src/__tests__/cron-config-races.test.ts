import { afterEach, beforeEach, expect, expectTypeOf, it, vi } from "vitest";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { BtrfsManager } from "../btrfs-manager.js";
import { EnvironmentChecker } from "../environment-check.js";
import { handleConfig } from "../handlers.js";
import { CrontabManager, register } from "../index.js";
import * as configFile from "../persist.js";
import { pluginState } from "../state.js";
import type { OpenClawPluginApi } from "../../types-shim.js";

const run = vi.hoisted(() =>
  vi.fn<(command: string, args: readonly string[]) => Promise<{ stdout: string; stderr: string }>>(),
);

vi.mock("child_process", () => ({
  execFile: Object.assign(vi.fn(), { [Symbol.for("nodejs.util.promisify.custom")]: run }),
}));
const api = { on() {}, registerTool() {} } as unknown as OpenClawPluginApi;
const initialState = { ...pluginState };
const schedule = "0 * * * *";
const unrelated = "MAILTO=someone@example.test\n";
let root: string;
let first: string;
let second: string;
let crontab: string;
let independentJobs: string;
let beforeWrite: (() => Promise<void>) | undefined;

beforeEach(async () => {
  root = fs.mkdtempSync(path.join(os.tmpdir(), "ws-ckpt-cron-config-"));
  first = path.join(root, "a");
  second = path.join(root, "b");
  fs.mkdirSync(first);
  fs.mkdirSync(second);
  fs.writeFileSync(path.join(root, "ws-ckpt"), "", { mode: 0o700 });
  vi.stubEnv("PATH", root);
  vi.stubEnv("OPENCLAW_STATE_DIR", root);
  vi.stubEnv("OPENCLAW_CONFIG_PATH", path.join(root, "openclaw.json"));
  independentJobs =
    `10 * * * * ws-ckpt checkpoint -w '${first}' -s manual-a\n` +
    `20 * * * * ws-ckpt checkpoint -w '${second}' -s manual-b\n`;
  crontab = unrelated + independentJobs;
  beforeWrite = undefined;
  run.mockImplementation(async (command, args) => {
    expect(command).toBe("crontab");
    if (args[0] === "-l") return { stdout: crontab, stderr: "" };
    const proposed = fs.readFileSync(args[0], "utf8");
    await beforeWrite?.();
    crontab = proposed;
    return { stdout: "", stderr: "" };
  });
  vi.spyOn(BtrfsManager.prototype, "ensureWorkspace").mockResolvedValue(true);
  vi.spyOn(EnvironmentChecker.prototype, "check").mockResolvedValue({
    passed: true, cliAvailable: true, daemonRunning: true, errors: [], warnings: [],
  });
  expect(configFile.persistConfig({ workspace: first, cronSchedules: [schedule] })).toBe("");
  expect(await CrontabManager.sync(first, [schedule])).toBe(true);
  register(api);
});

afterEach(() => {
  Object.assign(pluginState, initialState);
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  run.mockReset();
  fs.rmSync(root, { recursive: true, force: true });
});

it("returns false from all public cron mutations when crontab cannot be read", async () => {
  expectTypeOf(CrontabManager.sync).returns.toEqualTypeOf<Promise<boolean>>();
  expectTypeOf(CrontabManager.syncWithRetry).returns.toEqualTypeOf<Promise<boolean>>();
  expectTypeOf(CrontabManager.remove).returns.toEqualTypeOf<Promise<boolean>>();
  expectTypeOf(CrontabManager.removeWithRetry).returns.toEqualTypeOf<Promise<boolean>>();
  run.mockRejectedValue(new Error("crontab unavailable"));

  expect(await CrontabManager.sync(first, [schedule])).toBe(false);
  expect(await CrontabManager.syncWithRetry(first, [schedule], 2)).toBe(false);
  expect(await CrontabManager.remove(first)).toBe(false);
  expect(await CrontabManager.removeWithRetry(first, 2)).toBe(false);
});

it.each([false, true])("keeps cron aligned with the workspace after reload (save fails: %s)", async (saveFails) => {
  if (saveFails) vi.spyOn(configFile, "persistConfig").mockReturnValue("disk full");

  let start!: () => void;
  let release!: () => void;
  const started = new Promise<void>((resolve) => { start = resolve; });
  const blocked = new Promise<void>((resolve) => { release = resolve; });
  beforeWrite = () => {
    beforeWrite = undefined;
    start();
    return blocked;
  };

  const change = handleConfig("update", "workspace", second);
  await started;
  try {
    register(api);
  } finally {
    release();
    await change;
  }

  const active = saveFails ? first : second;
  const inactive = saveFails ? second : first;
  expect(pluginState.resolvedConfig!.workspace).toBe(active);
  expect(configFile.loadPersistedConfig().workspace).toBe(active);
  await vi.waitFor(async () => {
    expect(await CrontabManager.listInstalled(active)).toEqual([schedule]);
    expect(await CrontabManager.listInstalled(inactive)).toEqual([]);
  });
  expect(crontab).toContain(unrelated + independentJobs);
});

it("clears schedules after a queued workspace migration", async () => {
  const change = handleConfig("update", "workspace", second);
  const disable = handleConfig("update", "cronSchedules", "set []");
  const results = await Promise.all([change, disable]);
  expect(results.every((result) => !result.isError)).toBe(true);
  expect(pluginState.resolvedConfig).toMatchObject({ workspace: second, cronSchedules: [] });
  expect(configFile.loadPersistedConfig()).toMatchObject({ workspace: second, cronSchedules: [] });
  expect(crontab).toBe(unrelated + independentJobs);
});

it("preserves the target workspace's independent jobs when switching with schedules disabled", async () => {
  expect((await handleConfig("update", "cronSchedules", "set []")).isError).toBeFalsy();
  expect(await CrontabManager.sync(second, [schedule])).toBe(true);

  expect((await handleConfig("update", "workspace", second)).isError).toBeFalsy();
  expect(configFile.loadPersistedConfig()).toMatchObject({ workspace: second, cronSchedules: [] });
  expect(crontab).toBe(unrelated + independentJobs);
});

it.each(["set []", 'set ["30 * * * *"]'])(
  "warns about jobs left by an older OpenClaw when changing schedules with %s",
  async (update) => {
    const otherJob = `20 * * * * ws-ckpt checkpoint -w '${second}' -s manual-b\n`;
    const legacyJob = `${schedule} '/usr/local/bin/ws-ckpt' checkpoint -w '${first}'` +
      ' -s "cron-$(date +\\%s)" -m "scheduled snapshot"' +
      ` --metadata '{"auto":true,"type":"cron"}' >/dev/null 2>&1\n`;
    const confirmedLegacyJob = legacyJob.replace("'/usr/local/bin/ws-ckpt'", "ws-ckpt")
      .replace(' -s "cron-', ' -i "cron-')
      .trimEnd() + " # ws-ckpt:openclaw\n";
    crontab = unrelated + otherJob + legacyJob + confirmedLegacyJob;

    const result = await handleConfig("update", "cronSchedules", update);

    expect(result.isError).toBeFalsy();
    expect(result.text).toContain("Unmarked ws-ckpt checkpoint jobs");
    expect(result.text).toContain(first);
    expect(result.text).toContain("may still run");
    expect(result.text).toContain("crontab -e");
    const disabled = update === "set []";
    if (disabled) expect(result.text).toContain("disabled in OpenClaw");
    expect(crontab).toContain(unrelated + otherJob + legacyJob);
    expect(crontab).not.toContain(confirmedLegacyJob);
    expect(await CrontabManager.listInstalled(first)).toEqual(disabled ? [] : ["30 * * * *"]);
  },
);
