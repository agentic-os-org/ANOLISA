import { describe, it, expect } from "vitest";
import { createSummarizer, fallbackSummary } from "../src/summarize.js";
import type { RuntimeLlmCompleteFn } from "../src/summarize.js";

describe("fallbackSummary", () => {
  it("keeps the last code point at the fallback limit", () => {
    const boundary = "a".repeat(79) + "🚀";
    expect(fallbackSummary("\n\nuser: " + boundary)).toBe(boundary);
    expect(fallbackSummary(boundary + "z")).toBe(boundary + "...");
  });

  it.each(["👍🏽", "🇨🇳", "👨‍👩‍👧", "e\u0301"])(
    "keeps %s whole at the fallback limit",
    (grapheme) => {
      const fits = "a".repeat(80 - [...grapheme].length);
      expect(fallbackSummary(fits + grapheme + "z")).toBe(fits + grapheme + "...");
      expect(fallbackSummary(fits + "a" + grapheme)).toBe(fits + "a...");
    },
  );

  it("returns short text as-is", () => {
    expect(fallbackSummary("hello world")).toBe("hello world");
  });

  it("truncates long text to 80 chars", () => {
    const long = "a".repeat(200);
    const result = fallbackSummary(long);
    expect(result).toBe("a".repeat(80) + "...");
  });

  it("strips role prefix", () => {
    expect(fallbackSummary("user: what is the plan?")).toBe("what is the plan?");
  });

  it("uses first non-empty line", () => {
    expect(fallbackSummary("\n\nuser: hello\nassistant: hi")).toBe("hello");
  });
});

describe("createSummarizer", () => {
  it("returns LLM result when successful", async () => {
    const mockLlm: RuntimeLlmCompleteFn = async () => ({
      text: "Discussed database selection and chose PostgreSQL.",
    });
    const summarize = createSummarizer(mockLlm);
    const result = await summarize("user: what database?\nassistant: PostgreSQL");
    expect(result).toBe("Discussed database selection and chose PostgreSQL.");
  });

  it("falls back when LLM returns empty", async () => {
    const mockLlm: RuntimeLlmCompleteFn = async () => ({ text: "" });
    const summarize = createSummarizer(mockLlm);
    const result = await summarize("user: hello world");
    expect(result).toEqual({ preview: "hello world" });
  });

  it("falls back when LLM throws", async () => {
    const mockLlm: RuntimeLlmCompleteFn = async () => {
      throw new Error("LLM unavailable");
    };
    const summarize = createSummarizer(mockLlm);
    const result = await summarize("user: hello world");
    expect(result).toEqual({ preview: "hello world" });
  });
});
