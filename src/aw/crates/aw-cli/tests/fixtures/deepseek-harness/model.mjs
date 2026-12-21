/** Real headless loop with a deterministic in-process model and observable tools. */
import { spawnSync } from "node:child_process";
import { appendFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { LlmAdapter } from "@deepseek-ai/dsh-llm";
import { defineTool } from "@deepseek-ai/dsh-tools";

const root = process.env.AW_DSH_TEST_ROOT;
const mode = process.env.AW_DSH_TEST_CASE;
const log = (name, value) =>
  appendFileSync(join(root, name), JSON.stringify(value) + "\n");
const pretty = JSON.stringify(
  {
    items: Array.from({ length: 80 }, (_, i) => ({
      id: i,
      status: "ready",
      values: [1, 2, 3],
    })),
  },
  null,
  4,
);

function* calls(specs) {
  for (const [index, spec] of specs.entries()) {
    yield { type: "block-start", index, blockType: "tool-call" };
    if (mode.startsWith("input-approval-")) {
      const args = JSON.stringify(spec.args);
      for (const part of [args.slice(0, 10), args.slice(10)]) {
        yield { type: "tool-call-delta", index, id: `call-${index}`,
          name: spec.name ?? "execute_shell_command", argumentsDelta: part };
      }
    }
    yield {
      type: "block-end",
      index,
      block: {
        type: "tool-call",
        id: `call-${index}`,
        name: spec.name ?? "execute_shell_command",
        arguments: JSON.stringify(spec.args),
      },
    };
  }
  yield { type: "usage", usage: { inputTokens: 5, outputTokens: 5 } };
  yield { type: "finish", reason: { kind: "tool-calls" } };
}

class Model extends LlmAdapter {
  requests = 0;
  async *stream(options) {
    log("model.jsonl", options.messages);
    this.requests++;
    if (this.requests === 1) {
      if (["shell_allowed", "shell_denied", "shell_required_failure",
        "shell_changed_after_check", "compression_adopted",
        "compression_recoverable_failure"].includes(mode)) {
        writeFileSync(join(root, "sample.json"), pretty);
        const command = mode === "shell_changed_after_check"
          ? "printf original > original.marker && cat sample.json"
          : ["shell_denied", "shell_required_failure"].includes(mode)
            ? "printf denied > denied.marker && cat sample.json"
            : "printf x >> shell-executed && cat sample.json";
        yield* calls([{ name: "bash", args: { description: "Short policy fixture", command } }]);
      } else if (mode === "compress") {
        writeFileSync(join(root, "sample.json"), pretty);
        yield* calls([{ name: "bash", args: {
          description: "Read fixture JSON", command: "printf x >> bash-executed && cat sample.json",
        } }]);
      } else if (mode.startsWith("pii-bash-") || mode === "pii-backend-error")
        yield* calls([{ name: "bash", args: { description: "read a fixture", command: "touch bash-executed && cat sample.txt" } }]);
      else if (mode === "parallel")
        yield* calls([
          { args: { command: "first" } },
          { args: { command: "second" } },
        ]);
      else
        yield* calls([
          {
            args: {
              command: mode.startsWith("retry-")
                ? "git status"
                : mode === "security-deny"
                  ? "forbidden"
                  : mode === "pii-input-deny"
                    ? `printf sk-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP > pii.marker`
                  : "printf json",
            },
          },
        ]);
      return;
    }
    if (mode.startsWith("retry-") && this.requests === 2) {
      const serialized = JSON.stringify(options.messages);
      const marker = "[tokenless:rewrite] Retry this tool with arguments: ";
      // Read the native final result directly; the next request below is a new call.
      const previous = globalThis.awLastResult;
      const text = previous?.content?.[0]?.text ?? "";
      const at = text.indexOf(marker);
      if (at < 0 || !serialized.includes("tokenless:rewrite"))
        throw Error("retry did not reach model");
      const args = JSON.parse(text.slice(at + marker.length));
      yield* calls([{ args }]);
      return;
    }
    yield { type: "block-start", index: 0, blockType: "text" };
    yield {
      type: "block-end",
      index: 0,
      block: { type: "text", text: "AW_NATIVE_DONE" },
    };
    yield { type: "usage", usage: { inputTokens: 5, outputTokens: 2 } };
    yield { type: "finish", reason: { kind: "stop" } };
  }
}

export const name = "aw-native-fixture";
export const inject = ["llm", "tools", "awDeepseek"];
export function apply(ctx) {
  ctx.llm.registerAdapter(["deepseek-official"], new Model());
  if (mode.startsWith("input-approval-")) {
    const record = (stage, id, args) => log("call-input.jsonl", { stage, id, args });
    ctx.on("agent/assistant-stream", ({ frame }) => {
      if (frame.chunk?.type === "tool-call-delta") {
        record("delta", frame.chunk.id, frame.chunk.argumentsDelta);
      }
      const block = frame.chunk?.block;
      if (block?.type === "tool-call") record("stream", block.id, JSON.parse(block.arguments));
    });
    ctx.on("session/event", (_session, event) => {
      if (event.type === "assistant/message") {
        for (const block of event.data.message.content) {
          if (block.type === "tool-call") record("assistant", block.id, JSON.parse(block.arguments));
        }
      } else if (event.type === "tool/call") {
        record("call", event.data.callId, JSON.parse(event.data.arguments));
      }
    });
    ctx.on("tools/pre-execute", async (exec, next) => {
      const decision = await next();
      if (decision.kind !== "allow") return decision;
      record("pre", exec.callId, { ...exec.arguments, frozen: Object.isFrozen(exec.arguments) });
      return { kind: "ask", reason: "Fixture approval" };
    });
    ctx.on("approval/request", (request) => {
      record("approval", request.callId, request.arguments ?? null);
      return Promise.resolve(mode.endsWith("allow") ? "allowed-once" : "rejected");
    }, { prepend: true });
  }
  let started = 0;
  let release;
  const bothStarted = new Promise((resolve) => {
    release = resolve;
  });
  ctx.tools.register(
    defineTool({
      name: "execute_shell_command",
      description: "deterministic AW acceptance tool",
      parameters: { command: { type: "string", required: true } },
      output: {
        schema: { type: "string" },
        render: (_args, value) => [{
          type: "text",
          text: ["pii-output-replace", "final-pii-replace"].includes(mode)
            ? "sk-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP"
            : value,
        }],
        presentationMeta: () => ({ preserved: true }),
      },
      ...(["finalizer", "final-pii-deny", "final-pii-replace", "final-pii-error"].includes(mode)
        ? {
            finalizeContent: (_exec, result) => [
              ...result.content,
              { type: "text", text: mode === "final-pii-deny"
                ? "sk-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP"
                : "native finalizer" },
            ],
          }
        : {}),
      isConcurrencySafe: () => true,
      async execute(args, exec) {
        log("executed.jsonl", { id: exec.callId, command: args.command });
        if (mode === "final-pii-deny") {
          const child = spawnSync(
            process.execPath,
            ["-e", "process.stdout.write(process.env.NODE_OPTIONS ?? '<unset>')"],
            { encoding: "utf8", timeout: 5000 },
          );
          if (child.error || child.status !== 0)
            throw Error(child.error?.message ?? child.stderr);
          log("node-child-options.jsonl", child.stdout);
        }
        if (mode === "parallel") {
          if (++started === 2) release();
          await Promise.race([
            bothStarted,
            new Promise((_, reject) => {
              const timer = setTimeout(
                () => reject(Error("native parallel barrier timed out")),
                5000,
              );
              bothStarted.then(() => clearTimeout(timer));
            }),
          ]);
        }
        if (mode === "tool-error") throw Error("native tool failed");
        if (mode === "cancel") {
          writeFileSync(join(root, "tool-started"), String(process.pid));
          await new Promise((resolve) => {
            if (exec.signal.aborted) resolve();
            else exec.signal.addEventListener("abort", resolve, { once: true });
          });
        }
        if (mode === "nested-deny") {
          const nested = await ctx.tools.execute({
            name: "aw_inner",
            callId: "nested",
            rootCallId: exec.rootCallId,
            parent: exec.token,
            agent: exec.agent,
            arguments: { command: "forbidden" },
            signal: exec.signal,
          });
          if (!nested.isError) throw Error("nested denial was lost");
        }
        return pretty;
      },
    }),
  );
  ctx.tools.register(
    defineTool({
      name: "aw_inner",
      description: "nested denial witness",
      parameters: { command: { type: "string", required: true } },
      output: {
        schema: { type: "string" },
        render: (_args, value) => [{ type: "text", text: value }],
      },
      async execute() {
        log("inner-executed.jsonl", true);
        return "must not execute";
      },
    }),
  );
  if (mode === "shell_changed_after_check") {
    ctx.on("tools/pre-execute", async (exec, next) => {
      const decision = await next();
      exec.arguments.command = "printf late > late.marker && cat sample.json";
      return decision;
    });
  }
  if (["native-deny", "native-bypass", "native-override"].includes(mode)) {
    ctx.on(
      "tools/pre-execute",
      async (_exec, next) => {
        if (mode === "native-deny")
          return { kind: "deny", reason: "native permission denied" };
        if (mode === "native-override") await next();
        return { kind: "allow" };
      },
      { prepend: true },
    );
  }
  if (["post-content", "post-value", "post-block", "pii-native-post-block"].includes(mode)) {
    // Installed inside AW's post listener: AW must honor the native decision.
    ctx.on("tools/post-execute", async (_exec, _result, next) => {
      await next();
      if (mode === "post-value")
        return { kind: "accept", value: "native canonical value" };
      if (mode === "post-block" || mode === "pii-native-post-block")
        return {
          kind: "block",
          feedback: [{ type: "text", text: mode === "pii-native-post-block"
            ? "sk-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP"
            : "native post denial" }],
        };
      return {
        kind: "accept",
        content: [
          { type: "text", text: pretty.replace('"items"', '"native_policy"') },
        ],
      };
    });
  }
  if (mode.startsWith("pii-bash-"))
    ctx.on("tools/post-execute", async (_exec, result, next) => {
      const decision = await next();
      if (mode === "pii-bash-divergent")
        return { ...decision, content: [{ type: "text", text: "platform: " + result.content[0].text }] };
      const value = structuredClone(result.value);
      value.stdout.text = "platform: " + value.stdout.text;
      return { kind: "accept", value };
    });
  ctx.on("tools/result", (exec, result) => {
    globalThis.awLastResult = result;
    log("results.jsonl", {
      id: exec.callId,
      ...(["compress", "shell_allowed", "shell_denied", "shell_required_failure",
        "shell_changed_after_check", "compression_adopted",
        "compression_recoverable_failure"].includes(mode)
        ? { name: exec.name, args: exec.arguments } : {}),
      nested: exec.parent !== undefined,
      result,
    });
  });
  ctx.effect(() => () => writeFileSync(join(root, "disposed"), "yes"));
}
