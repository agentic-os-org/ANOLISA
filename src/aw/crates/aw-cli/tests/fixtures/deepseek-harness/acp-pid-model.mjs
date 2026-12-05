/** Capture model-facing tool messages from the rc.5 Agent loop without a remote model. */
import { appendFileSync } from "node:fs";
import { join } from "node:path";
import { LlmAdapter } from "@deepseek-ai/dsh-llm";

const command = "printf x >> bash-count && cat sample.json";
const args = { command, description: "Read the compression fixture" };

class Model extends LlmAdapter {
  requests = 0;

  async *stream({ messages }) {
    const tools = messages.filter(message => message.role === "tool");
    appendFileSync(join(process.env.AW_DSH_TEST_ROOT, "model.jsonl"), JSON.stringify(tools) + "\n");
    if (++this.requests > 6) throw Error("Unexpected extra model request");
    const first = this.requests % 2 === 1;
    const block = first
      ? { type: "tool-call", id: `call-${this.requests}`, name: "bash", arguments: JSON.stringify(args) }
      : { type: "text", text: "DONE" };
    yield { type: "block-start", index: 0, blockType: block.type };
    yield { type: "block-end", index: 0, block };
    yield { type: "usage", usage: { inputTokens: 5, outputTokens: 2 } };
    yield { type: "finish", reason: { kind: first ? "tool-calls" : "stop" } };
  }
}

export const name = "aw-acp-pid-model";
export const inject = ["llm", "tools", "workingDirectory"];
export function apply(ctx) {
  const model = new Model();
  ctx.llm.registerAdapter(["deepseek-official"], model);
  ctx.on("system-prompt/assemble", async (_assembly, { agent, signal }, next) => {
    // Move after the first admitted Bash call so the next turn must refresh its Scope.
    if (model.requests === 4)
      await ctx.workingDirectory.set(agent, join(process.env.AW_DSH_TEST_ROOT, "changed"), signal);
    return next();
  });
  ctx.on("tools/result", (exec, result) => {
    appendFileSync(join(process.env.AW_DSH_TEST_ROOT, "tools.jsonl"), JSON.stringify({ id: exec.callId, args: exec.arguments, result }) + "\n");
  });
}
