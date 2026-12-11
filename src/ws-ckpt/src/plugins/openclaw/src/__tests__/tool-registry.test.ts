import { describe, it, expect } from "vitest";
import { registerTools } from "../tool-registry.js";
import type { OpenClawPluginApi } from "../../types-shim.js";

type Registered = Record<string, unknown> | ((context: unknown) => Record<string, unknown>);

function registeredTool(name: string): Record<string, any> {
  const tools = new Map<string, Registered>();
  const api = {
    registerTool: (tool: Registered, opts: { name: string }) => tools.set(opts.name, tool),
  } as unknown as OpenClawPluginApi;
  registerTools(api);
  const registration = tools.get(name);
  expect(registration, `${name} not registered`).toBeDefined();
  return (typeof registration === "function" ? registration({}) : registration) as Record<string, any>;
}

describe("ws-ckpt-rollback schema", () => {
  it("describes numAncestors with the CLI's -n semantics", () => {
    // `ws-ckpt rollback -n 1` selects HEAD itself and the handler passes
    // numAncestors through unchanged. With autoCheckpoint on, HEAD is the
    // snapshot taken when the previous turn finished, so 1 does not undo it.
    const description: string =
      registeredTool("ws-ckpt-rollback").parameters.properties.numAncestors.description;
    expect(description).not.toContain("undo last turn");
    expect(description).toContain("1 = the latest checkpoint (HEAD)");
    expect(description).toContain("N+1");
    // A manual checkpoint inside a turn adds a link to the chain, so N+1 only
    // holds with one end-of-turn checkpoint per turn; keep that qualification.
    expect(description).toContain("including manual ones");
    expect(description).toContain("only when");
    expect(description).toContain("verified target");
  });
});
