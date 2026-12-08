/** The test application owns the presenter and attempts one duplicate reply. */
import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { rpc } from "../../../../../sdk/typescript/src/transport.mjs";

const root = process.env.AW_APPROVAL_FIXTURE;
const sdk = pathToFileURL(process.env.AW_APPROVAL_FIXTURE_SDK + "/");
const { installOpenClawExecApprovals } = await import(new URL("index.mjs", sdk));

const endpoint = join(root, "state/aw.sock");
async function duplicate(q) {
  const status = await rpc(endpoint, null, { method: "status" }, 1000);
  const scope = status.result.instances.find(row => row.instance_id === q.instanceId);
  const limit = Math.min(Date.now() + 2000, q.expiresAtMs);
  while (!existsSync(join(root, "workspace/ALLOW")) && Date.now() < limit) await delay(10);
  if (Date.now() >= limit || !scope?.parent_instance_id) throw Error("duplicate test missed the original call");
  try {
    await rpc(endpoint, status.identity, {
      method: "approval_reply", instance_id: scope.parent_instance_id,
      response: { version: q.version, requestId: q.requestId, decision: "allow_once" },
    }, 1000);
    throw Error("duplicate accepted");
  } catch (error) {
    if (!["approval_closed", "approval_unknown"].includes(error.code)) throw error;
    writeFileSync(join(root, "duplicate.json"), JSON.stringify({ rejected: true }));
  }
}
// The test application also owns an independent native operator approval UI.
async function attachNativeApprover(command, decision) {
  const entry = pathToFileURL(join(process.env.AW_APPROVAL_FIXTURE_NATIVE, "dist/plugin-sdk/gateway-runtime.js"));
  const { createOperatorApprovalsGatewayClient } = await import(entry);
  const connected = Promise.withResolvers();
  const client = await createOperatorApprovalsGatewayClient({
    config: JSON.parse(readFileSync(process.env.OPENCLAW_CONFIG_PATH, "utf8")),
    clientDisplayName: "Native fixture approver",
    onHelloOk: connected.resolve, onConnectError: connected.reject,
    async onEvent({ event, payload }) {
      if (event !== "exec.approval.requested" || payload.request.command !== command) return;
      try {
        await client.request("exec.approval.resolve", { id: payload.id, decision });
        writeFileSync(join(root, `native-${decision}.json`), JSON.stringify({ broker: "exec", decision }));
      } finally {
        client.stop();
      }
    },
  });
  client.start();
  await connected.promise;
}
let waiting = 0;
let paired;
const bothPresented = new Promise(resolve => { paired = resolve; });
await installOpenClawExecApprovals({
  configFile: join(root, "aw.json"), executable: process.env.AW_APPROVAL_FIXTURE_BINARY,
  async onApprovalRequested(request, signal) {
    appendFileSync(join(root, "requests.jsonl"), JSON.stringify(request) + "\n");
    const command = JSON.parse(request.toolCall.rawInputJson).command;
    if (command.endsWith("/HOSTPROMPT")) await attachNativeApprover(command, "deny");
    if (command.endsWith("/HOSTDRIFT")) await attachNativeApprover(command, "allow-once");
    if (command.endsWith("/ALLOW") || command.endsWith("/REJECT")) {
      if (++waiting === 2) paired();
      await Promise.race([bothPresented, delay(3000)]);
      if (waiting !== 2) throw Error("concurrent requests did not overlap");
    }
    if (command.endsWith("/ALLOW")) {
      void duplicate(request).catch(error => writeFileSync(join(root, "duplicate.json"), JSON.stringify({ error: error.message })));
    }
    if (command.endsWith("/EXPIRE")) {
      if (!signal.aborted) await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }));
      return "cancelled";
    }
    if (command.endsWith("/REJECT")) return "reject_once";
    if (command.endsWith("/CANCEL")) return "cancelled";
    return "allow_once";
  },
});

// Replace the directory after Gateway validation, when dispatching to the real broker.
const host = pathToFileURL(join(process.env.AW_APPROVAL_FIXTURE_NATIVE, "dist/host-S-RnY5QX.mjs"));
const { t: Broker } = await import(host);
const transmit = Broker.prototype.transmit;
Broker.prototype.transmit = function (message) {
  const cwd = message.options?.cwd?.awExecDirectory?.path;
  if (cwd === join(root, "workspace/swap")) {
    renameSync(cwd, cwd + "-original");
    mkdirSync(cwd);
  }
  return transmit.call(this, message);
};
