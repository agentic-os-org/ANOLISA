import assert from "node:assert/strict";
import test from "node:test";
import {
  DEFAULT_SOURCE_EVENTS,
  LanguageSource,
  confirmSourceRoutes,
  sourceCapabilities,
} from "../src/sources.mjs";

const presenter = { onApprovalRequested: () => "cancelled" };

test("a presenter uses the default event set regardless of order or duplicates", () => {
  const defaults = [...DEFAULT_SOURCE_EVENTS];
  const expected = sourceCapabilities(undefined, presenter);
  assert.ok(expected.events["permission.request"].includes("ask"));
  for (const events of [
    defaults,
    [...defaults.toReversed(), "tool.before"],
    [...defaults, "permission.request"],
  ]) {
    assert.deepEqual(sourceCapabilities(events, presenter), expected);
  }
  assert.equal(sourceCapabilities(defaults).events["permission.request"], undefined);
});

test("permission sessions respect the source event selection", async (t) => {
  const options = { endpoint: "/tmp/unused.sock", target: "app", ...presenter };
  const source = LanguageSource.create({ ...options, events: [...DEFAULT_SOURCE_EVENTS] });
  t.after(() => source.close());
  const session = source.session({ events: ["permission.request"] });
  assert.deepEqual(session.events, ["permission.request"]);

  for (const event of ["tool.before", "tool.after"]) {
    const narrow = LanguageSource.create({ ...options, events: [event] });
    t.after(() => narrow.close());
    const declared = narrow.instance.options.capabilities.events;
    assert.equal(declared[event].includes("ask"), event === "tool.before");
    assert.throws(() => narrow.session({ events: ["permission.request"] }), {
      code: "admission_event_unavailable",
    });
  }
});

test("route confirmation checks per-event effects and failure actions", () => {
  const base = sourceCapabilities();
  const interactive = sourceCapabilities(undefined, { ...presenter, withholdResult: true });
  const confirm = (caps, event, options) =>
    confirmSourceRoutes(caps, { hooks: [{ event, step: "check", ...options }] });

  for (const on_error of ["bogus", null, undefined, 0, [], {}]) {
    assert.equal(confirm(base, "tool.before", { on_error }), false);
  }
  const ask = { on_error: "block", ask: true };
  assert.equal(confirm(base, "tool.before", { on_error: "block" }), true);
  assert.equal(confirm(base, "tool.before", ask), false);
  assert.equal(confirm(interactive, "tool.before", ask), true);
  assert.equal(confirm(interactive, "tool.after", { ask: true }), false);
  assert.equal(confirm(base, "tool.after", { on_error: "block" }), false);
  assert.equal(confirm(base, "tool.after", { block: true }), false);
  const withhold = { on_error: "withhold_result" };
  assert.equal(confirm(base, "tool.after", withhold), false);
  assert.equal(confirm(interactive, "tool.after", withhold), true);
  assert.equal(confirm(base, "tool.after"), true);
  assert.equal(confirm(base, "tool.after", { step: "$aw.observe", on_error: "report" }), true);
  assert.equal(confirm(interactive, "permission.request", {
    step: "$aw.permission", on_error: "block",
  }), true);
});
