import { DatabaseSync } from "node:sqlite";
import { expect, it, vi } from "vitest";
import * as connection from "../src/db/connection.js";

it("closes the handle when the first PRAGMA fails", () => {
  const failure = new Error("journal unavailable");
  const exec = vi.spyOn(DatabaseSync.prototype, "exec").mockImplementationOnce(() => {
    throw failure;
  });
  try {
    expect(() => connection.createConnection(":memory:")).toThrow(failure);
    expect(exec).toHaveBeenCalledWith("PRAGMA journal_mode = WAL");
    expect(exec.mock.contexts[0].isOpen).toBe(false);
  } finally {
    vi.restoreAllMocks();
  }
});
