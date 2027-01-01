import { afterEach, expect, it, vi } from "vitest";
import { CommandExecutor } from "../commands.js";
import { handleConfig } from "../handlers.js";
import { pluginState } from "../state.js";

const zeroDurations = ["0d", "00H", "+0m", "0s", "0m", "0h", "0w", "0.0d"];
const disabled = JSON.stringify({ schema: "ws-ckpt-policy/v1", effective: { is_disabled: true } });
const unparseable = [
  "",
  "not JSON",
  JSON.stringify({ schema: "ws-ckpt-policy/v1" }),
  JSON.stringify({ schema: "ws-ckpt-policy/v2", effective: { is_disabled: true } }),
];

afterEach(() => {
  vi.restoreAllMocks();
  pluginState.resolvedConfig = null;
});

async function update(key: string, value: string, stdout: string) {
  pluginState.resolvedConfig = { workspace: "/ws", autoCheckpoint: false };
  const config = vi.spyOn(CommandExecutor.prototype, "config").mockResolvedValue({
    exitCode: 0, stdout, stderr: "", usedWorkspace: "/ws",
  });
  const result = await handleConfig("update", key, value);
  expect(config).toHaveBeenCalledTimes(1);
  expect(result.isError).toBe(false);
  expect(result.text).not.toContain("auto-cleanup enabled");
  return result.text;
}

it.each([...zeroDurations, "7d"])("reports the effective disabled policy for %s", async (value) => {
  expect(await update("maxSnapshotsDuration", value, disabled)).toContain(`(auto-cleanup disabled, keep ${value})`);
});

it.each(zeroDurations)("avoids claiming cleanup is enabled for %s without JSON", async (value) => {
  expect(await update("maxSnapshotsDuration", value, "not JSON")).toContain("auto-cleanup status unknown");
});

it("does not infer activation from an age policy missing is_disabled", async () => {
  const effective = { auto_cleanup_keep: { mode: "age", raw: "0d", secs: 0 } };
  await update("maxSnapshotsDuration", "0d", JSON.stringify({ schema: "ws-ckpt-policy/v1", effective }));
});

it.each([
  ["maxSnapshotsNum", "7"],
  ["maxSnapshotsDuration", "7d"],
])("reports status unknown for %s when the update output is unparseable", async (key, value) => {
  for (const stdout of unparseable) {
    vi.restoreAllMocks();
    expect(await update(key, value, stdout)).toContain("auto-cleanup status unknown");
  }
});
