import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import { functionCodeSha256 } from "../src/profile-source.mjs";
import { SourceDenied, SourceResultWithheld } from "../src/sources.mjs";
import {
  appFixture,
  installProfile,
  policyFixture,
  profile,
  toolRoutes,
} from "./profile-fixture.mjs";

async function withClient(t, routes, run, customFields) {
  const { root, entry } = appFixture(t, {
    "main.cjs": `
      exports.Client = class Client {
        calls = [];
        async callTool(params) {
          this.calls.push(params);
          if (params.name === "nullable") return { value: null, status: "ok" };
          if (params.name === "empty") return { content: [] };
          return { content: [{ type: "text", text: params.arguments?.command ?? "empty" }], isError: false };
        }
      };
    `,
  });
  const sdk = createRequire(entry)("profile-fixture");
  const document = JSON.parse(
    readFileSync(
      new URL(
        "../../../crates/aw-contracts/src/instrumentation/builtin/mcp.client.ts.json",
        import.meta.url,
      ),
    ),
  );
  const seam = document.targets[0];
  const service = await policyFixture(t, root, routes);
  const source = await installProfile(
    t,
    profile(
      [
        {
          ...seam,
          fields: customFields ?? seam.fields,
          module: "profile-fixture",
          code_sha256: functionCodeSha256(sdk.Client.prototype.callTool),
        },
      ],
      { origin: customFields ? "custom" : "builtin" },
    ),
    { resolveFrom: entry },
  );
  await source.activate({ endpoint: service.endpoint, target: "fixture" });
  try {
    await run(new sdk.Client(), service);
  } finally {
    await source.teardown();
  }
}

test("MCP client enforces the request and first text result at callTool", async (t) => {
  await withClient(t, toolRoutes, async (client, service) => {
    const call = (args) => client.callTool({ name: "echo", arguments: args });
    await assert.rejects(call({ command: "blocked" }), SourceDenied);
    assert.deepEqual(client.calls, []);
    for (const name of ["echo", "supply"]) {
      const request = { name };
      const result = await client.callTool(request);
      assert.deepEqual(request, { name });
      assert.equal(
        result.content[0].text,
        name === "echo" ? "empty" : "supplied",
      );
      assert.deepEqual(
        service
          .events()
          .filter((e) => e.event === "tool.before")
          .at(-1).input,
        {},
      );
    }
    assert.deepEqual(client.calls.splice(0), [
      { name: "echo" },
      { name: "supply", arguments: { command: "supplied" } },
    ]);
    await assert.rejects(call(null), {
      code: "source_tool_input_object_required",
    });
    const accessor = {
      name: "echo",
      get arguments() {
        assert.fail("getter invoked");
      },
    };
    await assert.rejects(client.callTool(accessor), {
      code: "source_input_isolation_required",
    });
    const original = { command: "raw:input" };
    assert.equal((await call(original)).content[0].text, "safe:input");
    assert.deepEqual(original, { command: "raw:input" });
    assert.deepEqual(await call({ command: "replace" }), {
      content: [{ type: "text", text: "clean" }],
      isError: false,
    });
    await assert.rejects(
      call({ command: "withhold" }),
      (error) => error instanceof SourceResultWithheld && error.toolExecuted,
    );
    assert.deepEqual(
      client.calls.map(({ arguments: args }) => args.command),
      ["safe:input", "replace", "withhold"],
    );
  });
});

for (const [effect, on_error] of [
  ["observe", "report"],
  ["observe", "withhold_result"],
  ["replace_result", "report"],
  ["replace_result", "withhold_result"],
]) {
  test(`MCP empty result with ${effect} and ${on_error}`, async (t) => {
    await withClient(
      t,
      [
        {
          event: "tool.after",
          step: "after",
          on_error,
          replace_result: effect === "replace_result",
          budget_ms: 1000,
          event_tools: ["native:sdk:*"],
          step_tools: ["native:sdk:empty"],
        },
        {
          event: "tool.after",
          step: "strict-event",
          on_error: "withhold_result",
          budget_ms: 1000,
          event_tools: ["native:sdk:echo"],
          step_tools: ["*"],
        },
        {
          event: "tool.after",
          step: "strict-step",
          on_error: "withhold_result",
          budget_ms: 1000,
          event_tools: ["*"],
          step_tools: ["native:sdk:echo"],
        },
      ],
      async (client, service) => {
        const call = client.callTool({ name: "empty" });
        if (on_error === "report") {
          assert.deepEqual(await call, { content: [] });
          assert.equal(service.events().at(-1).result, null);
        } else {
          await assert.rejects(
            call,
            (e) => e instanceof SourceResultWithheld && e.toolExecuted,
          );
        }
        assert.deepEqual(client.calls, [{ name: "empty" }]);
      },
    );
  });
}

test("custom text result delivers explicit null to a replace_result/report callback", async (t) => {
  await withClient(
    t,
    [
      {
        event: "tool.after",
        step: "filter",
        replace_result: true,
        on_error: "report",
        budget_ms: 1000,
      },
    ],
    async (client, service) => {
      const result = await client.callTool({ name: "nullable", arguments: {} });
      assert.deepEqual(result, { value: null, status: "ok" });
      assert.deepEqual(
        service.events().map(({ result }) => result),
        [null],
      );
    },
    {
      tool_name: { from: "arg.0.name", codec: "text" },
      input: { from: "arg.0.arguments", codec: "json" },
      result: { from: "result.value", codec: "text" },
    },
  );
});
