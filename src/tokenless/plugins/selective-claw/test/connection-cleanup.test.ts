import { throws } from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { describe, expect, it, vi } from "vitest";
import { closeConnection, createConnection } from "../src/db/connection.js";

describe("createConnection", () => {
  it.each([false, true])(
    "closes the SQLite handle after a PRAGMA failure (close throws: %s)",
    (closeThrows) => {
      const setupError = new Error("database is locked");
      let opened: DatabaseSync | undefined;
      const exec = vi.spyOn(DatabaseSync.prototype, "exec");
      exec.mockImplementationOnce(function (this: DatabaseSync) {
        opened = this;
        throw setupError;
      });
      const originalClose = DatabaseSync.prototype.close;
      const close = vi.spyOn(DatabaseSync.prototype, "close");
      if (closeThrows) {
        close.mockImplementationOnce(function (this: DatabaseSync) {
          originalClose.call(this);
          throw new Error("close failed");
        });
      }

      try {
        throws(() => createConnection(":memory:"), (error) => error === setupError);
        expect(close).toHaveBeenCalledTimes(1);
        expect(() => opened?.prepare("SELECT 1").get()).toThrow();
      } finally {
        exec.mockRestore();
        close.mockRestore();
        if (opened) closeConnection(opened);
      }
    },
  );

  it("returns a usable open connection when PRAGMA setup succeeds", () => {
    const db = createConnection(":memory:");
    try {
      expect(db.prepare("SELECT 1 AS ok").get()?.ok).toBe(1);
    } finally {
      closeConnection(db);
    }
  });
});
