import { describe, it, expect, vi } from "vitest";
import {
  parseWorkspaceCleanupJson,
  PluginConfigManager,
  DEFAULT_CONFIG,
} from "../config.js";

// ---------------------------------------------------------------------------
// parseWorkspaceCleanupJson
// ---------------------------------------------------------------------------

describe("parseWorkspaceCleanupJson", () => {
  const v1 = (effective: unknown) =>
    JSON.stringify({ schema: "ws-ckpt-policy/v1", effective });

  it("returns parse-error for invalid JSON", () => {
    const r = parseWorkspaceCleanupJson("not json");
    expect(r.kind).toBe("parse-error");
  });

  it("returns parse-error for non-object root", () => {
    const r = parseWorkspaceCleanupJson('"hello"');
    expect(r.kind).toBe("parse-error");
  });

  it("returns parse-error for null root", () => {
    const r = parseWorkspaceCleanupJson("null");
    expect(r.kind).toBe("parse-error");
  });

  it("returns parse-error for wrong schema", () => {
    const r = parseWorkspaceCleanupJson(JSON.stringify({ schema: "v99" }));
    expect(r.kind).toBe("parse-error");
    if (r.kind === "parse-error") expect(r.reason).toContain("v99");
  });

  it("returns parse-error for missing effective", () => {
    const r = parseWorkspaceCleanupJson(
      JSON.stringify({ schema: "ws-ckpt-policy/v1" }),
    );
    expect(r.kind).toBe("parse-error");
  });

  it("returns parse-error for non-object effective", () => {
    const r = parseWorkspaceCleanupJson(v1("string"));
    expect(r.kind).toBe("parse-error");
  });

  it("returns disabled when is_disabled is true", () => {
    const r = parseWorkspaceCleanupJson(v1({ is_disabled: true }));
    expect(r).toEqual({ kind: "disabled" });
  });

  it("returns count mode", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "count", count: 5 } }),
    );
    expect(r).toEqual({ kind: "count", num: 5 });
  });

  it("returns count zero", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "count", count: 0 } }),
    );
    expect(r).toEqual({ kind: "count", num: 0 });
  });

  it("rejects NaN count", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "count", count: NaN } }),
    );
    expect(r.kind).toBe("parse-error");
  });

  it("rejects float count", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "count", count: 3.5 } }),
    );
    expect(r.kind).toBe("parse-error");
  });

  it("rejects negative count", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "count", count: -1 } }),
    );
    expect(r.kind).toBe("parse-error");
  });

  it("accepts count at the u32 ceiling", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "count", count: 4294967295 } }),
    );
    expect(r).toEqual({ kind: "count", num: 4294967295 });
  });

  it("rejects count above the u32 ceiling", () => {
    // 2**53 is still a safe integer; the daemon's `keep` is u32, so no
    // legitimate policy can carry it.
    for (const count of [4294967296, 2 ** 53, 1e15]) {
      const r = parseWorkspaceCleanupJson(
        v1({ auto_cleanup_keep: { mode: "count", count } }),
      );
      expect(r.kind).toBe("parse-error");
    }
  });

  it("rejects string count", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "count", count: "5" } }),
    );
    expect(r.kind).toBe("parse-error");
  });

  it("returns age mode", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "age", raw: "7d" } }),
    );
    expect(r).toEqual({ kind: "age", duration: "7d" });
  });

  it("rejects non-string raw in age mode", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "age", raw: 42 } }),
    );
    expect(r.kind).toBe("parse-error");
  });

  it("returns parse-error for unknown mode", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: { mode: "fancy" } }),
    );
    expect(r.kind).toBe("parse-error");
  });

  it("returns parse-error for missing auto_cleanup_keep", () => {
    const r = parseWorkspaceCleanupJson(v1({ is_disabled: false }));
    expect(r.kind).toBe("parse-error");
  });

  it("returns parse-error for non-object auto_cleanup_keep", () => {
    const r = parseWorkspaceCleanupJson(
      v1({ auto_cleanup_keep: "string" }),
    );
    expect(r.kind).toBe("parse-error");
  });
});

// ---------------------------------------------------------------------------
// PluginConfigManager
// ---------------------------------------------------------------------------

describe("PluginConfigManager", () => {
  it("uses DEFAULT_CONFIG when no user config", () => {
    const mgr = new PluginConfigManager();
    const cfg = mgr.getConfig();
    expect(cfg.autoCheckpoint).toBe(DEFAULT_CONFIG.autoCheckpoint);
  });

  it("merges user config over defaults", () => {
    const mgr = new PluginConfigManager({ autoCheckpoint: true });
    expect(mgr.getConfig().autoCheckpoint).toBe(true);
  });

  it("getConfig returns a copy", () => {
    const mgr = new PluginConfigManager();
    const a = mgr.getConfig();
    const b = mgr.getConfig();
    expect(a).not.toBe(b);
    expect(a).toEqual(b);
  });

  it.each([{ schedules: [] }, { schedules: ["0 * * * *"] }])("isolates returned schedule snapshots: $schedules", ({ schedules }) => {
    const expected = schedules;
    const mgr = new PluginConfigManager({ cronSchedules: expected });
    const snapshot = mgr.getConfig();
    snapshot.cronSchedules!.push("unvalidated schedule");

    expect(mgr.getConfig().cronSchedules).toEqual(expected);
    expect(mgr.getConfig().cronSchedules).not.toBe(snapshot.cronSchedules);
    expect(expected).not.toContain("unvalidated schedule");
  });

  it("validate returns valid with no errors", () => {
    const mgr = new PluginConfigManager();
    const v = mgr.validate();
    expect(v.valid).toBe(true);
    expect(v.errors).toHaveLength(0);
  });

  it("filters invalid cron expressions from config", () => {
    const mgr = new PluginConfigManager({
      cronSchedules: ["0 * * * *", "bad", "5 4 * * *"],
    });
    const cfg = mgr.getConfig();
    expect(cfg.cronSchedules).toEqual(["0 * * * *", "5 4 * * *"]);
  });

  it("keeps all valid cron expressions", () => {
    const mgr = new PluginConfigManager({
      cronSchedules: ["0 * * * *", "5 4 * * *"],
    });
    expect(mgr.getConfig().cronSchedules).toEqual(["0 * * * *", "5 4 * * *"]);
  });

  it("preserves explicit undefined cronSchedules", () => {
    const mgr = new PluginConfigManager({ cronSchedules: undefined });
    expect(mgr.getConfig().cronSchedules).toBeUndefined();
  });

  it.each([
    { label: "string", raw: "0 * * * *", expectedType: "string" },
    { label: "number", raw: 42, expectedType: "number" },
    { label: "boolean", raw: true, expectedType: "boolean" },
    { label: "null", raw: null, expectedType: "null" },
    { label: "legacy map object", raw: { "/ws": ["0 * * * *"] }, expectedType: "object" },
  ])("falls back to empty array for non-array cronSchedules ($label)", ({ raw, expectedType }) => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      const mgr = new PluginConfigManager({
        cronSchedules: raw as unknown as string[],
      });
      const first = mgr.getConfig();
      const second = mgr.getConfig();
      expect(first.cronSchedules).toEqual([]);
      expect(first.cronSchedules).not.toBe(second.cronSchedules);
      expect(warnSpy).toHaveBeenCalledWith(
        expect.stringContaining(`got ${expectedType}`),
      );
    } finally {
      warnSpy.mockRestore();
    }
  });

  it("handles circular object cronSchedules without throwing", () => {
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      const mgr = new PluginConfigManager({
        cronSchedules: circular as unknown as string[],
      });
      expect(mgr.getConfig().cronSchedules).toEqual([]);
      expect(warnSpy).toHaveBeenCalledWith(
        expect.stringContaining("got object"),
      );
    } finally {
      warnSpy.mockRestore();
    }
  });

  it("trims space/tab padding, deduplicates schedules, ignores blanks, and warns on non-string entries", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      const mgr = new PluginConfigManager({
        cronSchedules: [
          "  0 * * * *  ",
          "   ",
          "\t",
          "0 * * * *",
          "0 * * * *\n",
          "\r30 2 * * *",
          "15 4 * * *",
          "\t15 4 * * *\t",
          42 as unknown as string,
          null as unknown as string,
          undefined as unknown as string,
          { bad: true } as unknown as string,
        ],
      });
      expect(mgr.getConfig().cronSchedules).toEqual(["0 * * * *", "15 4 * * *"]);
      expect(warnSpy).toHaveBeenCalledWith(
        expect.stringContaining("Ignoring invalid cron expression"),
      );
      expect(warnSpy.mock.calls[0][0]).toContain("42");
      expect(warnSpy.mock.calls[0][0]).toContain('"bad":true');
      expect(warnSpy).not.toHaveBeenCalledWith(expect.stringContaining("cron jobs may still be active"));
    } finally {
      warnSpy.mockRestore();
    }
  });

  it.each([
    { schedules: ["0 * * * *\n", "bad"] },
    { schedules: "bad" as unknown as string[] },
  ])("warns about existing jobs when the configured schedules are unusable: %j", ({ schedules }) => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      const mgr = new PluginConfigManager({ cronSchedules: schedules });
      expect(mgr.getConfig().cronSchedules).toEqual([]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining("cron jobs may still be active"));
    } finally {
      warn.mockRestore();
    }
  });

  it("ignores blank-only cronSchedules entries without warning", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      const mgr = new PluginConfigManager({
        cronSchedules: ["   ", "\t\t", "  30 1 * * *  ", "\t30 1 * * *\t"],
      });
      expect(mgr.getConfig().cronSchedules).toEqual(["30 1 * * *"]);
      expect(warnSpy).not.toHaveBeenCalled();
    } finally {
      warnSpy.mockRestore();
    }
  });

  it("preserves first-seen order when deduplicating space and tab padded schedules", () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      const mgr = new PluginConfigManager({
        cronSchedules: [
          "\t45 6 * * 1-5\t",
          "0 * * * *",
          "  45 6 * * 1-5  ",
          "15 2 * * *",
          "  0 * * * * ",
        ],
      });
      expect(mgr.getConfig().cronSchedules).toEqual([
        "45 6 * * 1-5",
        "0 * * * *",
        "15 2 * * *",
      ]);
      expect(warnSpy).not.toHaveBeenCalled();
    } finally {
      warnSpy.mockRestore();
    }
  });

  it("getConfig returns undefined instead of throwing if internal cronSchedules is non-array", () => {
    const mgr = new PluginConfigManager();
    (mgr as unknown as { config: { cronSchedules: unknown } }).config.cronSchedules = 123;
    expect(mgr.getConfig().cronSchedules).toBeUndefined();
  });
});

// ---------------------------------------------------------------------------
// DEFAULT_CONFIG
// ---------------------------------------------------------------------------

describe("DEFAULT_CONFIG", () => {
  it("has expected shape", () => {
    expect(DEFAULT_CONFIG.autoCheckpoint).toBe(false);
    expect(typeof DEFAULT_CONFIG.workspace).toBe("string");
  });
});
