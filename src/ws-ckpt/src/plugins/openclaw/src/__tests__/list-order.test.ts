import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BtrfsManager } from "../btrfs-manager.js";
import { handleListCheckpoints } from "../handlers.js";
import { pluginState } from "../state.js";
import type { CommandOutput } from "../types.js";

// The daemon lists snapshots oldest-first; the tool shows them newest-first.
const row = (snapshot: string, day: string) => ({ snapshot, meta: { created_at: `2026-12-${day}T00:00:00Z` } });
const listOf = (...rows: ReturnType<typeof row>[]): CommandOutput => ({ exitCode: 0, stdout: JSON.stringify(rows), stderr: "" });
const ids = (text: string) => text.match(/snap-[a-z]+/g);

let manager: BtrfsManager;
let list: ReturnType<typeof vi.fn>;

function pendingList(): (output: CommandOutput) => void {
  let finish!: (output: CommandOutput) => void;
  list.mockReturnValueOnce(new Promise<CommandOutput>((resolve) => { finish = resolve; }));
  return finish;
}

beforeEach(async () => {
  const config = { workspace: "/ws", autoCheckpoint: false };
  manager = new BtrfsManager(config);
  list = vi.fn().mockResolvedValue(listOf());
  (manager as any).executor = { init: vi.fn().mockResolvedValue(listOf()), list };
  await manager.initialize("/ws");
  pluginState.manager = manager;
  pluginState.environmentReady = true;
  pluginState.resolvedConfig = config;
});

afterEach(() => {
  pluginState.manager = null;
  pluginState.environmentReady = false;
  pluginState.resolvedConfig = null;
});

it("shows a serial list newest-first", async () => {
  list.mockResolvedValueOnce(listOf(row("snap-old", "01"), row("snap-new", "02")));
  expect(ids((await handleListCheckpoints()).text)).toEqual(["snap-new", "snap-old"]);
});

it.each(["first", "second"] as const)("shows the same rows in the same order when the %s of two parallel lists finishes first", async (early) => {
  // Equal timestamps keep the daemon's order on both return paths.
  const rows = listOf(row("snap-old", "01"), row("snap-tiea", "02"), row("snap-tieb", "02"), row("snap-new", "03"));
  const finishFirst = pendingList();
  const finishSecond = pendingList();
  const first = handleListCheckpoints();
  const second = handleListCheckpoints();
  const [finishEarly, finishLate] = early === "first" ? [finishFirst, finishSecond] : [finishSecond, finishFirst];
  finishEarly(rows);
  await Promise.resolve();
  finishLate(rows);

  const responses = await Promise.all([first, second]);
  expect(responses.map((response) => response.isError)).toEqual([false, false]);
  expect(responses[0].text).toBe(responses[1].text);
  expect(ids(responses[0].text)).toEqual(["snap-new", "snap-tiea", "snap-tieb", "snap-old"]);
});

it("orders a list that finishes after a newer cache update without overwriting that cache", async () => {
  const finishStale = pendingList();
  const finishFresh = pendingList();
  const stale = handleListCheckpoints();
  const fresh = handleListCheckpoints();
  finishFresh(listOf(row("snap-old", "01"), row("snap-mid", "02"), row("snap-new", "03")));
  expect(ids((await fresh).text)).toEqual(["snap-new", "snap-mid", "snap-old"]);
  finishStale(listOf(row("snap-old", "01"), row("snap-mid", "02")));

  expect(ids((await stale).text)).toEqual(["snap-mid", "snap-old"]);
  expect(manager.getStore().getAll().map((item) => item.snapshot)).toEqual(["snap-new", "snap-mid", "snap-old"]);
});
