// Local deterministic Responses endpoint and presenter; only the pinned native
// app-server executes the tool. Each thread intentionally reuses the same call ID.
import { createServer } from "node:http";
import { once } from "node:events";
import { appendFile, readFile } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";
import { rpc } from "../sdk/typescript/src/transport.mjs";
import { startCodexWorker } from "../sdk/typescript/src/codex-worker.mjs";

const [awExecutable, executable, configFile, descriptorFile, evidence] = process.argv.slice(2);
const trace = row => appendFile(evidence, JSON.stringify(row) + "\n");
const seen = new Set();
const pair = Promise.withResolvers();
let waiting = 0;

async function model(req, res) {
  if (req.headers.authorization !== "Bearer fixture-key") throw Error("Missing test credential");
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const body = JSON.parse(Buffer.concat(chunks));
  const { thread_id: thread, turn_id: turn } = body.client_metadata;
  const prompt = body.input.filter(it => it.role === "user").at(-1).content.at(-1).text;
  let item = { type: "message", role: "assistant", id: "final", status: "completed",
    content: [{ type: "output_text", text: "done", annotations: [] }] };
  if (!seen.has(turn)) {
    seen.add(turn);
    if (!/^(policy|cmd|patch)-[a-z-]+$/.test(prompt)) throw Error("Unexpected test case");
    const cmd = 'printf x >> ' + prompt;
    const args = { cmd, ...(prompt.startsWith("cmd-") && {
      sandbox_permissions: "require_escalated", justification: "Native fixture",
    }), ...(prompt.endsWith("cwd") && { workdir: "relative" }) };
    let raw = "  " + JSON.stringify(args, null, 1).replace(/}$/, prompt.endsWith("lossy")
      ? ',"max_output_tokens":9007199254740993}' : "}") + " ";
    if (prompt.endsWith("-member")) {
      const key = prompt.endsWith("escaped-member") ? String.raw`"\u0063md"` : '"cmd"';
      raw = raw.replace("{", `{${key}: "pwd",`);
    }
    const call = prompt.startsWith("patch-")
      ? { type: "custom_tool_call", name: "apply_patch", input:
          "*** Begin Patch\n*** Add File: " + prompt + "\n+x\n*** End Patch" }
      : { type: "function_call", name: "exec_command", arguments: raw };
    Object.assign(call, { id: "fc_1", call_id: "shared-id" });
    try {
      item = await worker.gateToolCall(thread, turn, call);
      if (prompt.endsWith("duplicate")) {
        let refused = false;
        try { await worker.gateToolCall(thread, turn, call); } catch { refused = true; }
        if (!refused) throw Error("Duplicate admitted");
        await trace({ duplicateRefused: true, thread, turn });
      }
    } catch (err) {
      await trace({ rejected: prompt, thread, turn, error: err.message });
    }
    await trace({ prompt, thread, turn, raw, released: item.type !== "message" });
  }
  const response = { id: "r_" + turn, object: "response", status: "completed", output: [item],
    usage: { input_tokens: 4, output_tokens: 4, total_tokens: 8 } };
  const events = [
    { type: "response.created", response: { ...response, status: "in_progress", output: [] } },
    { type: "response.output_item.added", output_index: 0, item },
    { type: "response.output_item.done", output_index: 0, item },
    { type: "response.completed", response },
  ];
  res.writeHead(200, { "content-type": "text/event-stream" });
  res.end(events.map(event => "data: " + JSON.stringify(event) + "\n\n").join(""));
}
const server = createServer((req, res) => model(req, res).catch(error => {
  console.error(error); res.writeHead(500); res.end();
}));
server.listen(0, "127.0.0.1");
await once(server, "listening");
const worker = await startCodexWorker({
  awExecutable, executable, configFile, descriptorFile, port: server.address().port,
  modelCatalogFile: process.env.CODEX_HOME + "/models.json",
  gateway: { provider: "gateway", name: "Fixture", envKey: "LOCAL_CODEX_GATEWAY_KEY" },
  async onApprovalRequested(request, signal) {
    await trace({ request });
    const input = request.toolCall.rawInputJson;
    if (input.includes("duplicate-reply")) {
      const owner = JSON.parse(await readFile(configFile + ".owner", "utf8"));
      const { endpoint } = JSON.parse(await readFile(descriptorFile, "utf8"));
      const { identity } = await rpc(endpoint, null, { method: "status" }, 2000);
      const reply = decision => rpc(endpoint, identity, { method: "approval_reply", instance_id: owner,
        response: { version: request.version, requestId: request.requestId, decision } }, 2000);
      await reply("reject_once");
      try { await reply("allow_once"); }
      catch (error) { await trace({ duplicateReply: error.code, thread: request.sessionId }); }
      return "reject_once";
    }
    if (input.includes("pair")) {
      if (++waiting === 2) pair.resolve();
      await pair.promise;
    }
    if (input.includes("timeout")) await delay(5000, undefined, { signal });
    if (input.includes("reject")) return "reject_once";
    if (input.includes("cancel")) return "cancelled";
    return "allow_once";
  },
});
try { await worker.done; } finally { server.closeAllConnections(); server.close(); }
