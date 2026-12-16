import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BtrfsManager } from "../btrfs-manager.js";
import { CommandExecutor } from "../commands.js";
import { handleDelete, handleListCheckpoints } from "../handlers.js";
import { pluginState } from "../state.js";

const good = [{ snapshot: "snapshot-a", meta: { created_at: "2026-10-05T00:00:00Z", message: "original" } }];
const ok = (stdout: string) => ({ exitCode: 0, stdout, stderr: "" });
let manager: BtrfsManager;
let executor: {
  init: ReturnType<typeof vi.fn>;
  list: ReturnType<typeof vi.fn>;
  rollback: ReturnType<typeof vi.fn>;
  cleanup: ReturnType<typeof vi.fn>;
  checkpoint: ReturnType<typeof vi.fn>;
};

beforeEach(async () => {
  const config = { workspace: "/ws", autoCheckpoint: false };
  manager = new BtrfsManager(config);
  executor = {
    init: vi.fn().mockResolvedValue(ok("")),
    list: vi.fn().mockResolvedValue(ok(JSON.stringify(good))),
    rollback: vi.fn().mockResolvedValue(ok("rolled back")),
    cleanup: vi.fn().mockResolvedValue(ok("cleaned")),
    checkpoint: vi.fn().mockResolvedValue(ok("created")),
  };
  (manager as any).executor = executor;
  await manager.initialize("/ws");
  pluginState.manager = manager;
  pluginState.environmentReady = true;
  pluginState.resolvedConfig = config;
});

afterEach(() => {
  vi.restoreAllMocks();
  pluginState.manager = null;
  pluginState.environmentReady = false;
  pluginState.resolvedConfig = null;
});

it.each(["{truncated", "", "null", "{}", '"not a list"', "[null]", "[{}]"])(
  "rejects invalid CLI list %s and preserves the last valid cache",
  async (stdout) => {
    const cached = manager.getStore().getAll();
    executor.list.mockResolvedValue(ok(stdout));
    await expect(manager.listCheckpoints()).rejects.toThrow("Failed to list checkpoints:");
    expect(manager.getStore().getAll()).toEqual(cached);
    const response = await handleListCheckpoints();
    expect(response.isError).toBe(true);
    expect(response.text).toContain("Failed to list checkpoints:");
    expect(response.text).not.toContain("No checkpoints");
  },
);

it("accepts a genuine empty JSON list and replaces the valid cache", async () => {
  executor.list.mockResolvedValue(ok("[]"));
  expect(await manager.listCheckpoints()).toEqual([]);
  expect(manager.getStore().count).toBe(0);
  expect((await handleListCheckpoints()).isError).toBe(false);
});

it("retains nested summary fields and supported legacy top-level entries", async () => {
  executor.list.mockResolvedValue(ok(JSON.stringify([
    { snapshot: "new", meta: { message: "nested", created_at: "2026-10-05T00:00:00Z", metadata: { kind: "new" } }, detail: "summary", omitted_fields: ["metadata"] },
    { id: "legacy", message: "top-level", createdAt: "2026-10-04T00:00:00Z" },
  ])));
  const entries = await manager.listCheckpoints();
  expect(entries.find((entry) => entry.snapshot === "new")).toMatchObject({ message: "nested", metadata: { kind: "new" }, detail: "summary", omittedFields: ["metadata"] });
  expect(entries.find((entry) => entry.snapshot === "legacy")).toMatchObject({ message: "top-level", createdAt: "2026-10-04T00:00:00Z", detail: "full" });
});

it("keeps nonzero CLI exits as errors without parsing their stdout", async () => {
  executor.list.mockResolvedValue({ exitCode: 1, stdout: "[]", stderr: "daemon is not running" });
  const response = await handleListCheckpoints();
  expect(response.isError).toBe(true);
  expect(response.text).toContain("daemon");
  expect(manager.getStore().getAll()[0].snapshot).toBe("snapshot-a");
});

it("does not erase the cache when a successful rollback's refresh is malformed", async () => {
  executor.list.mockResolvedValue(ok("{truncated"));
  expect((await manager.rollback("snapshot-a")).success).toBe(true);
  expect(manager.getStore().getAll()[0].snapshot).toBe("snapshot-a");
});

it.each(["snapshot-a", "not-yet-cached"])(
  "does not cache a late list containing the deleted snapshot %s",
  async (snapshot) => {
    vi.spyOn(CommandExecutor.prototype, "delete").mockResolvedValue(ok(""));
    let finish!: (output: ReturnType<typeof ok>) => void;
    executor.list.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));

    const listing = manager.listCheckpoints();
    expect((await handleDelete(snapshot)).isError).toBe(false);
    const afterDelete = manager.getStore().getAll();
    expect(afterDelete.map((item) => item.snapshot)).not.toContain(snapshot);

    finish(ok(JSON.stringify([{ snapshot }])));
    await listing;
    expect(manager.getStore().getAll()).toEqual(afterDelete);

    executor.list.mockResolvedValueOnce(ok(JSON.stringify([{ snapshot: "new" }])));
    await manager.listCheckpoints();
    expect(manager.getStore().getAll().map((item) => item.snapshot)).toEqual(["new"]);
  },
);

it("reconciles cleanup refresh on a delayed delete callback without keeping stale snapshots", async () => {
  manager.getStore().setAll([
    { snapshot: "anchor", createdAt: "2026-10-01T00:00:00Z" },
    { snapshot: "old", createdAt: "2026-10-02T00:00:00Z" },
    { snapshot: "doomed", createdAt: "2026-10-03T00:00:00Z" },
    { snapshot: "keep", createdAt: "2026-10-04T00:00:00Z" },
  ]);

  let finishDelete!: (output: ReturnType<typeof ok>) => void;
  let finishRefresh!: (output: ReturnType<typeof ok>) => void;
  vi.spyOn(CommandExecutor.prototype, "delete").mockReturnValueOnce(
    new Promise((resolve) => { finishDelete = resolve; }),
  );
  executor.list.mockReturnValueOnce(
    new Promise((resolve) => { finishRefresh = resolve; }),
  );

  const deleting = handleDelete("doomed");
  const cleaning = manager.cleanup(1);
  await Promise.resolve();

  finishDelete(ok(""));
  expect((await deleting).isError).toBe(false);

  finishRefresh(ok(JSON.stringify([
    { snapshot: "keep", meta: { created_at: "2026-10-04T00:00:00Z" } },
  ])));
  const result = await cleaning;

  expect(result.success).toBe(true);
  expect(result.remainingCount).toBe(1);
  expect(manager.getStore().getAll().map((item) => item.snapshot)).toEqual(["keep"]);
});

it("keeps concurrent deletions excluded and additions intact when cleanup refresh resolves late", async () => {
  manager.getStore().setAll([
    { snapshot: "old", createdAt: "2026-10-01T00:00:00Z" },
    { snapshot: "doomed", createdAt: "2026-10-02T00:00:00Z" },
    { snapshot: "keep", createdAt: "2026-10-03T00:00:00Z" },
  ]);

  let finishDelete!: (output: ReturnType<typeof ok>) => void;
  let finishRefresh!: (output: ReturnType<typeof ok>) => void;
  vi.spyOn(CommandExecutor.prototype, "delete").mockReturnValueOnce(
    new Promise((resolve) => { finishDelete = resolve; }),
  );
  executor.list.mockReturnValueOnce(
    new Promise((resolve) => { finishRefresh = resolve; }),
  );

  const deleting = handleDelete("doomed");
  const cleaning = manager.cleanup(2);
  await Promise.resolve();

  finishDelete(ok(""));
  expect((await deleting).isError).toBe(false);
  expect((await manager.createCheckpoint({ id: "fresh" })).success).toBe(true);

  finishRefresh(ok(JSON.stringify([
    { snapshot: "doomed", meta: { created_at: "2026-10-02T00:00:00Z" } },
    { snapshot: "keep", meta: { created_at: "2026-10-03T00:00:00Z" } },
  ])));
  const result = await cleaning;

  expect(result.success).toBe(true);
  expect(result.remainingCount).toBe(2);
  expect(manager.getStore().getAll().map((item) => item.snapshot)).toEqual(["fresh", "keep"]);
});

it("does not overwrite a newer completed list when a cleanup refresh returns late", async () => {
  let finishCleanupList!: (output: ReturnType<typeof ok>) => void;
  let finishNewerList!: (output: ReturnType<typeof ok>) => void;
  executor.list
    .mockReturnValueOnce(new Promise((resolve) => { finishCleanupList = resolve; }))
    .mockReturnValueOnce(new Promise((resolve) => { finishNewerList = resolve; }));

  const cleaning = manager.cleanup(1);
  await Promise.resolve();
  const listing = manager.listCheckpoints();
  await Promise.resolve();

  finishNewerList(ok(JSON.stringify([
    { snapshot: "newer", meta: { created_at: "2026-01-02T00:00:00Z" } },
  ])));
  await listing;

  finishCleanupList(ok(JSON.stringify([
    { snapshot: "older", meta: { created_at: "2026-01-01T00:00:00Z" } },
  ])));
  const result = await cleaning;

  expect(result.success).toBe(true);
  expect(result.remainingCount).toBe(1);
  expect(manager.getStore().getAll().map((item) => item.snapshot)).toEqual(["newer"]);
});

it("preserves newer cleanup(1) cache and remainingCount when cleanup(2) refresh returns late", async () => {
  manager.getStore().setAll([
    { snapshot: "old", createdAt: "2026-10-01T00:00:00Z" },
    { snapshot: "doomed", createdAt: "2026-10-02T00:00:00Z" },
    { snapshot: "keep", createdAt: "2026-10-03T00:00:00Z" },
  ]);

  let finishCleanup2List!: (output: ReturnType<typeof ok>) => void;
  executor.list
    .mockReturnValueOnce(new Promise((resolve) => { finishCleanup2List = resolve; }))
    .mockResolvedValueOnce(ok(JSON.stringify([
      { snapshot: "keep", meta: { created_at: "2026-10-03T00:00:00Z" } },
    ])));

  const cleanup2 = manager.cleanup(2);
  await Promise.resolve();

  const cleanup1Result = await manager.cleanup(1);
  expect(cleanup1Result.success).toBe(true);
  expect(cleanup1Result.remainingCount).toBe(1);
  expect(manager.getStore().getAll().map((item) => item.snapshot)).toEqual(["keep"]);

  finishCleanup2List(ok(JSON.stringify([
    { snapshot: "doomed", meta: { created_at: "2026-10-02T00:00:00Z" } },
    { snapshot: "keep", meta: { created_at: "2026-10-03T00:00:00Z" } },
  ])));
  const cleanup2Result = await cleanup2;

  expect(cleanup2Result.success).toBe(true);
  expect(cleanup2Result.remainingCount).toBe(1);
  expect(manager.getStore().getAll().map((item) => item.snapshot)).toEqual(["keep"]);
});

it("does not resurrect cleaned snapshots when two refreshes resolve out of order", async () => {
  let finishFirst!: (output: ReturnType<typeof ok>) => void;
  let finishSecond!: (output: ReturnType<typeof ok>) => void;
  executor.list
    .mockReturnValueOnce(new Promise((resolve) => { finishFirst = resolve; }))
    .mockReturnValueOnce(new Promise((resolve) => { finishSecond = resolve; }));

  const rollingBack = manager.rollback("keep");
  await Promise.resolve();
  const cleaning = manager.cleanup(1);
  await Promise.resolve();

  finishSecond(ok(JSON.stringify([
    { snapshot: "keep", meta: { created_at: "2026-10-04T00:00:00Z" } },
  ])));
  const cleanResult = await cleaning;
  expect(cleanResult.remainingCount).toBe(1);

  finishFirst(ok(JSON.stringify([
    { snapshot: "keep", meta: { created_at: "2026-10-04T00:00:00Z" } },
    { snapshot: "old", meta: { created_at: "2026-10-02T00:00:00Z" } },
  ])));
  await rollingBack;

  expect(manager.getStore().getAll().map((item) => item.snapshot)).toEqual(["keep"]);
});

it("prunes historical mutation log entries once no refresh is in flight", async () => {
  vi.spyOn(CommandExecutor.prototype, "delete").mockResolvedValue(ok(""));
  let finishRefresh!: (output: ReturnType<typeof ok>) => void;
  executor.list.mockReturnValueOnce(new Promise((resolve) => { finishRefresh = resolve; }));

  const cleaning = manager.cleanup(1);
  await Promise.resolve();
  expect((await handleDelete("transient-1")).isError).toBe(false);
  expect((manager.getStore() as any).mutations.size).toBe(1);

  finishRefresh(ok(JSON.stringify([])));
  await cleaning;
  expect((manager.getStore() as any).mutations.size).toBe(0);

  // Deletes while idle do not accumulate unbounded mutation history.
  expect((await handleDelete("transient-2")).isError).toBe(false);
  expect((manager.getStore() as any).mutations.size).toBe(0);
});
