import { describe, it, expect } from "vitest";
import { DatabaseSync } from "node:sqlite";
import { sanitizeFts5Query } from "../src/fts5-sanitize.js";

describe("sanitizeFts5Query", () => {
  it("replaces NUL with a separator so both terms survive", () => {
    expect(sanitizeFts5Query("foo\u0000bar")).toBe('"foo" "bar"');
  });

  it("quotes terms and phrases as before", () => {
    expect(sanitizeFts5Query('  "exact phrase"  alpha ')).toBe('"exact phrase" "alpha"');
    expect(sanitizeFts5Query("   ")).toBe('""');
  });

  it("produces an FTS5 expression that matches rows", () => {
    const db = new DatabaseSync(":memory:");
    db.exec(
      "CREATE VIRTUAL TABLE t USING fts5(x); INSERT INTO t VALUES('foo bar');",
    );
    const statement = db.prepare("SELECT x FROM t WHERE t MATCH ?");
    expect(statement.all(sanitizeFts5Query("foo\u0000bar"))).toHaveLength(1);
    expect(statement.all(sanitizeFts5Query("foo bar"))).toHaveLength(1);
  });
});
