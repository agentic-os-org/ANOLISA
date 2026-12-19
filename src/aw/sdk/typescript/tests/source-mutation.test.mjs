import assert from "node:assert/strict";
import { copyFileSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import path from "node:path";
import test from "node:test";

import {
  LanguageSource,
  SourceDenied,
  SourceResultWithheld,
  confirmSourceRoutes,
  sourceCapabilities,
} from "../src/sources.mjs";
import { BINARY, readProviderLog, startAwService } from "./source-mutation-fixture.mjs";

test("opt-in sourceCapabilities and lifecycle compatibility", () => {
  const base = sourceCapabilities(["tool.before", "tool.after"]);
  assert.equal(base.failure_actions, undefined);
  assert.equal(
    confirmSourceRoutes(base, {
      hooks: [{ event: "tool.after", on_error: "block" }],
    }),
    false,
  );
  assert.equal(
    confirmSourceRoutes(base, {
      hooks: [{ event: "tool.before", replace_input: true }],
    }),
    false,
  );
  assert.equal(
    confirmSourceRoutes(base, {
      hooks: [{ event: "tool.after", replace_result: true }],
    }),
    false,
  );
  assert.equal(
    confirmSourceRoutes(base, {
      hooks: [{ event: "tool.after", on_error: "withhold_result" }],
    }),
    false,
  );

  const full = sourceCapabilities(
    [
      "session.start",
      "turn.stop",
      "session.end",
      "input.submit",
      "tool.before",
      "tool.after",
    ],
    {
      replaceInput: true,
      replaceResult: true,
      withholdResult: true,
    },
  );
  assert.deepEqual(full.events["session.start"], ["observe"]);
  assert.deepEqual(full.events["turn.stop"], ["observe", "block"]);
  assert.deepEqual(full.events["session.end"], ["observe"]);
  assert.ok(full.events["tool.before"].includes("replace_input"));
  assert.ok(full.events["tool.after"].includes("replace_result"));
  assert.deepEqual(full.failure_actions, { "tool.after": ["withhold_result"] });
  assert.equal(
    confirmSourceRoutes(full, {
      hooks: [
        { event: "session.start" },
        { event: "turn.stop" },
        { event: "tool.before", replace_input: true },
        {
          event: "tool.after",
          replace_result: true,
          on_error: "withhold_result",
        },
      ],
    }),
    true,
  );
  assert.throws(
    () => sourceCapabilities(["tool.after"], { replaceInput: true }),
    { code: "semantic_event_unavailable" },
  );
  assert.throws(
    () => sourceCapabilities(["tool.before"], { withholdResult: true }),
    { code: "semantic_event_unavailable" },
  );
});

test(
  "Layer 1 rewrite, withhold and streaming boundaries against real AW service",
  { skip: !BINARY, timeout: 25000 },
  async () => {
    const root = mkdtempSync(path.join("/tmp", "awj1-"));
    const service = await startAwService(root);
    try {
      const source = LanguageSource.create({
        endpoint: service.endpoint,
        target: "app",
        availability: "required",
        replaceInput: true,
        replaceResult: true,
        withholdResult: true,
      });
      try {
        await source.connect();
        await source.withSession({ sessionId: "js-layer1" }, async (session) => {
          const executed = [];
          const wrapped = session.wrapTool(
            async (args) => {
              executed.push(args.command);
              return `out:${args.command}`;
            },
            { name: "shell" },
          );

          assert.equal(await wrapped({ command: "raw:hello" }), "out:safe:hello");
          assert.deepEqual(executed, ["safe:hello"]);

          await assert.rejects(
            wrapped({ command: "rewrite-to-deny" }),
            (err) => err instanceof SourceDenied && err.event === "tool.before",
          );
          assert.deepEqual(executed, ["safe:hello"]);

          assert.equal(await wrapped({ command: "SECRET" }), "out:[REDACTED]");

          const wrappedStruct = session.wrapTool(
            async (args) => ({ stdout: `data:${args.command}`, exit_code: 0 }),
            { name: "struct" },
          );
          assert.deepEqual(await wrappedStruct({ command: "SECRET" }), {
            stdout: "data:[REDACTED]",
            exit_code: 0,
          });

          await assert.rejects(
            wrapped({ command: "FAULT" }),
            (err) => err instanceof SourceResultWithheld && err.toolExecuted === true,
          );

          class Req {
            constructor(command) {
              this.command = command;
            }
          }
          const noApply = session.wrapTool(async (r) => r.command, {
            name: "obj",
            extractInput: (r) => ({ command: r.command }),
            snapshotArg: (r) => new Req(r.command),
          });
          await assert.rejects(noApply(new Req("raw:bad")), {
            code: "source_input_replace_unsupported",
          });
          const withApply = session.wrapTool(async (r) => r.command, {
            name: "obj",
            extractInput: (r) => ({ command: r.command }),
            applyInput: (u) => [new Req(u.command)],
            snapshotArg: (r) => new Req(r.command),
          });
          assert.equal(await withApply(new Req("raw:ok")), "safe:ok");

          let streamRuns = 0;
          async function* streamTool(args) {
            streamRuns++;
            yield `chunk:${args.command}`;
          }
          const unbuffered = session.wrapToolStream(streamTool, { name: "stream" });
          await assert.rejects(
            async () => {
              for await (const _ of unbuffered({ command: "ok" })) {
                /* empty */
              }
            },
            { code: "source_stream_withhold_requires_buffering" },
          );
          assert.equal(streamRuns, 0);

          const buffered = session.wrapToolStream(streamTool, {
            name: "stream",
            bufferStream: true,
            extractResult: (chunks) => chunks.join("\n"),
            applyResult: (_orig, rep) => rep.split("\n"),
          });
          const replaced = [];
          for await (const c of buffered({ command: "SECRET" })) replaced.push(c);
          assert.deepEqual(replaced, ["chunk:[REDACTED]"]);

          const leaked = [];
          await assert.rejects(
            async () => {
              for await (const c of buffered({ command: "FAULT" })) leaked.push(c);
            },
            (err) => err instanceof SourceResultWithheld,
          );
          assert.deepEqual(leaked, []);
        });
      } finally {
        await source.close();
      }
    } finally {
      await service.stop();
      rmSync(root, { recursive: true, force: true });
    }
  },
);

test(
  "one callback owns each tool phase across native and wrapped calls",
  { skip: !BINARY, timeout: 25000 },
  async (t) => {
    const root = mkdtempSync(path.join("/tmp", "aw-owners-"));
    const service = await startAwService(root);
    t.after(async () => {
      await service.stop();
      rmSync(root, { recursive: true, force: true });
    });
    const config = JSON.parse(readFileSync(path.join(root, "aw.json"), "utf8"));
    for (const event of ["tool.before", "tool.after"])
      config.spec.events[event].match = { tools: ["native:sdk:echo"] };
    for (const rewrite of [false, true]) {
      const source = LanguageSource.create({
        endpoint: service.endpoint,
        config: JSON.stringify(config),
        target: "app",
        replaceInput: true,
        replaceResult: true,
        withholdResult: true,
        nativeToolHooks: {
          "tool.before": {
            mode: "control",
            effects: rewrite ? ["observe", "block", "replace_input"] : ["observe", "block"],
            failure_actions: [],
          },
        },
      });
      try {
        await source.connect();
        await source.withSession({ sessionId: "mixed" }, async (session) => {
          const owners = session.toolOwners;
          assert.deepEqual(owners, {
            "tool.before": rewrite ? "native" : "js",
            "tool.after": "js",
          });
          const rpc = t.mock.method(session.task, "call");
          for (const toolSource of ["native", "js", undefined]) {
            const { callId, decision } = await session.beforeTool("other", {}, { toolSource });
            const reply = await session.afterTool("other", {}, Symbol(), { callId, toolSource });
            assert.equal(decision.coverage, toolSource === owners["tool.before"] ? "checked" : "not_configured");
            assert.equal(reply.coverage, toolSource === owners["tool.after"] ? "checked" : "not_configured");
          }
          assert.equal(rpc.mock.callCount(), 0);
          const calls = [];
          async function wrapped(input, callId) {
            if (owners["tool.before"] === "js")
              input = (await session.beforeTool("echo", input, { callId, toolSource: "js" })).input;
            calls.push(input.command);
            const result = "echo:" + input.command;
            const reply = await session.afterTool("echo", input, result, { callId, toolSource: "js" });
            return Object.hasOwn(reply, "replaced_result") ? reply.replaced_result : result;
          }
          async function invoke(input, callId) {
            if (owners["tool.before"] === "native")
              input = (await session.beforeTool("echo", input, { callId, toolSource: "native" })).input;
            return wrapped(input, callId);
          }
          await assert.rejects(invoke({ command: "rewrite-to-deny" }, "first"), SourceDenied);
          assert.equal(await invoke({ command: "raw:SECRET" }, "second"), "echo:safe:[REDACTED]");
          assert.deepEqual(calls, ["safe:SECRET"]);
        });
      } finally {
        await source.close();
      }
    }
    const expected = ["rewrite", "guard", "rewrite", "guard", "filter"];
    assert.deepEqual(readProviderLog(service.logPath).map(({ op }) => op), [...expected, ...expected]);
  },
);

test(
  "an unavailable best-effort replacement leaves the admitted observer in control",
  { skip: !BINARY, timeout: 15000 },
  async (t) => {
    const root = mkdtempSync(path.join("/tmp", "aw-optional-"));
    const service = await startAwService(root, { observeOnly: true });
    let source;
    t.after(async () => {
      await source?.close();
      await service.stop();
      rmSync(root, { recursive: true, force: true });
    });
    const config = JSON.parse(readFileSync(path.join(root, "aw.json"), "utf8"));
    const filter = { provider: "p", operation: "filter" };
    config.spec.events["tool.after"] = {
      enabled: true,
      steps: [
        { ...filter, id: "inspect", effects: ["observe"], on_error: "withhold_result", assurance: "enforce" },
        { ...filter, id: "compact", effects: ["replace_result"], on_error: "report", assurance: "best_effort" },
      ],
    };
    source = LanguageSource.create({
      endpoint: service.endpoint,
      target: "app",
      config: JSON.stringify(config),
      withholdResult: true,
      nativeToolHooks: {
        "tool.after": { mode: "observe", effects: ["observe"], failure_actions: [] },
      },
    });
    await source.connect();
    await source.withSession({}, async (session) => {
      assert.equal(session.toolOwners["tool.after"], "js");
      const { callId } = await session.beforeTool("echo", {}, { toolSource: "js" });
      const reply = await session.afterTool("echo", {}, "ok", { callId, toolSource: "js" });
      assert.equal(reply.coverage, "checked");
    });
    assert.deepEqual(readProviderLog(service.logPath).map(({ op }) => op), ["guard", "filter"]);
  },
);

test(
  "each session selects tool owners after optional Provider discovery",
  { skip: !BINARY, timeout: 25000 },
  async (t) => {
    const root = mkdtempSync(path.join("/tmp", "aw-discovery-"));
    const service = await startAwService(root, { observeOnly: true, explicitHooks: true });
    t.after(async () => {
      await service.stop();
      rmSync(root, { recursive: true, force: true });
    });
    const config = JSON.parse(readFileSync(path.join(root, "aw.json"), "utf8"));
    const { providers, events } = config.spec;
    const script = providers.p.transport.argv[1];
    const optional = path.join(root, "optional.py");
    providers.optional = structuredClone(providers.p);
    providers.optional.transport.argv[1] = optional;
    const filter = { operation: "filter", on_error: "report" };
    const inspect = { ...filter, id: "inspect", provider: "p", effects: ["observe"], assurance: "enforce" };
    const compact = { ...filter, id: "compact", provider: "optional", effects: ["replace_result"], assurance: "best_effort" };
    for (const steps of [[compact], [inspect, compact]]) {
      events["tool.after"] = { enabled: true, steps };
      const source = LanguageSource.create({
        endpoint: service.endpoint,
        target: "app",
        config: JSON.stringify(config),
        replaceResult: true,
        nativeToolHooks: {
          "tool.after": { mode: "observe", effects: ["observe"], failure_actions: [] },
        },
      });
      const check = (after) => source.withSession({}, async (session) => {
        const phases = new Set(session.task.routes.hooks.map(({ event }) => event));
        assert.deepEqual(new Set(Object.keys(session.toolOwners)), phases);
        assert.equal(session.toolOwners["tool.before"], "js");
        assert.equal(session.toolOwners["tool.after"], after);
      });
      try {
        copyFileSync(script, optional);
        await source.connect();
        await check("js");
        rmSync(optional);
        await check(steps.includes(inspect) ? "native" : undefined);
        copyFileSync(script, optional);
        await check("js");
      } finally {
        await source.close();
      }
    }
  },
);

test(
  "a rejected tool source leaves the same Task usable",
  { skip: !BINARY, timeout: 15000 },
  async (t) => {
    const root = mkdtempSync(path.join("/tmp", "aw-owner-"));
    const service = await startAwService(root, { observeOnly: true });
    const source = LanguageSource.create({
      endpoint: service.endpoint,
      target: "app",
      nativeToolHooks: {
        "tool.before": { mode: "observe", effects: ["observe"], failure_actions: [] },
      },
    });
    t.after(async () => {
      await source.close();
      await service.stop();
      rmSync(root, { recursive: true, force: true });
    });
    await source.connect();
    await source.withSession({ sessionId: "mixed" }, async (session) => {
      const { task } = session;
      const call = t.mock.method(task, "call");
      const close = t.mock.method(task, "closeEvent");
      const mismatch = { code: "sdk_tool_source_mismatch" };
      await assert.rejects(session.beforeTool("echo", {}), mismatch);
      await assert.rejects(session.beforeTool("echo", {}, { toolSource: "js" }), mismatch);
      assert.equal(call.mock.callCount(), 0);

      const hook = task.routes.hooks.find(({ event }) => event === "tool.before");
      const raw = {
        api_version: "aw-hook-source/v1",
        event: hook.event,
        session_id: "mixed",
        call_id: "raw",
        name: "echo",
        input: {},
        aw_tool_source: "js",
      };
      await assert.rejects(task.invoke(hook, raw), mismatch);
      await assert.rejects(task.invokeSemantic(hook, raw), mismatch);
      assert.equal(close.mock.callCount(), 0);
      await task.abortEvent(hook, raw);

      const reply = await session.beforeTool("echo", { ok: true }, { toolSource: "native" });
      assert.equal(reply.decision.coverage, "checked");
      assert.deepEqual(readProviderLog(service.logPath).map(({ input }) => input), [{ ok: true }]);
    });
  },
);
