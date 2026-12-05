import { describe, it, expect } from "vitest";
import { SnapshotStore } from "../snapshot-store.js";
import type { SnapshotInfo } from "../types.js";

function snap(id: string, date: string): SnapshotInfo {
  return { snapshot: id, createdAt: date, message: `msg-${id}` };
}

describe("SnapshotStore", () => {
  it("starts empty", () => {
    const store = new SnapshotStore();
    expect(store.count).toBe(0);
    expect(store.getAll()).toEqual([]);
  });

  it("add increases count", () => {
    const store = new SnapshotStore();
    store.add(snap("a", "2024-01-01T00:00:00Z"));
    expect(store.count).toBe(1);
  });

  it("add replaces duplicate", () => {
    const store = new SnapshotStore();
    store.add(snap("a", "2024-01-01T00:00:00Z"));
    store.add({ snapshot: "a", createdAt: "2024-01-02T00:00:00Z", message: "updated" });
    expect(store.count).toBe(1);
    expect(store.getAll()[0].message).toBe("updated");
  });

  it("setAll replaces everything", () => {
    const store = new SnapshotStore();
    store.add(snap("old", "2024-01-01T00:00:00Z"));
    store.setAll([snap("x", "2024-06-01T00:00:00Z"), snap("y", "2024-06-02T00:00:00Z")]);
    expect(store.count).toBe(2);
  });

  it("getAll returns newest first", () => {
    const store = new SnapshotStore();
    store.add(snap("old", "2024-01-01T00:00:00Z"));
    store.add(snap("new", "2024-12-31T00:00:00Z"));
    store.add(snap("mid", "2024-06-01T00:00:00Z"));
    const all = store.getAll();
    expect(all[0].snapshot).toBe("new");
    expect(all[1].snapshot).toBe("mid");
    expect(all[2].snapshot).toBe("old");
  });

  it("getAll preserves sub-millisecond newest-first ordering", () => {
    const store = new SnapshotStore();
    store.setAll([
      snap("old", "2026-10-05T12:00:00.123100Z"),
      snap("mid", "2026-10-05T12:00:00.1235Z"),
      snap("new", "2026-10-05T12:00:00.123900Z"),
    ]);
    expect(store.getAll().map((s) => s.snapshot)).toEqual(["new", "mid", "old"]);
  });

  it("getAll treats equal sub-millisecond instants with different precision consistently", () => {
    const store = new SnapshotStore();
    store.setAll([
      snap("first", "2026-10-05T12:00:00.123000Z"),
      snap("second", "2026-10-05T12:00:00.123Z"),
    ]);
    expect(store.getAll().map((s) => s.snapshot)).toEqual(["first", "second"]);
  });

  it("getAll orders one-nanosecond differences across timezone offsets", () => {
    const store = new SnapshotStore();
    store.setAll([
      snap("old", "2026-10-05T13:00:00.123456788+01:00"),
      snap("new", "2026-10-05T12:00:00.123456789Z"),
      snap("equal", "2026-10-05T07:00:00.123456789-05:00"),
    ]);
    expect(store.getAll().map((s) => s.snapshot)).toEqual(["new", "equal", "old"]);
  });

  it("getAll puts invalid timestamps after valid snapshots and keeps their relative order", () => {
    const store = new SnapshotStore();
    store.setAll([
      snap("old", "2026-10-05T12:00:00.123100Z"),
      snap("invalid-first", "unknown"),
      snap("new", "2026-10-05T12:00:00.123900Z"),
      snap("invalid-second", ""),
    ]);
    expect(store.getAll().map((s) => s.snapshot)).toEqual(["new", "old", "invalid-first", "invalid-second"]);
  });

  it("getAll returns a copy", () => {
    const store = new SnapshotStore();
    store.add(snap("a", "2024-01-01T00:00:00Z"));
    const a = store.getAll();
    const b = store.getAll();
    expect(a).not.toBe(b);
  });

  it("remove returns true and removes", () => {
    const store = new SnapshotStore();
    store.add(snap("a", "2024-01-01T00:00:00Z"));
    expect(store.remove("a")).toBe(true);
    expect(store.count).toBe(0);
  });

  it("remove returns false for missing", () => {
    const store = new SnapshotStore();
    expect(store.remove("nonexistent")).toBe(false);
  });

  it("setAll makes a defensive copy", () => {
    const store = new SnapshotStore();
    const input = [snap("a", "2024-01-01T00:00:00Z")];
    store.setAll(input);
    input.push(snap("b", "2024-02-01T00:00:00Z"));
    expect(store.count).toBe(1);
  });
});
