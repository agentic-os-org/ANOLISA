import assert from "node:assert/strict";
import { createQoderRemoteMcpServer } from "../src/index.mjs";
import { Resident } from "../../../../crates/aw-adapter/native/qoder-sdk/resident.mjs";
import { admitMcp, dispatchMcp, managedMcpServer } from "../../../../crates/aw-adapter/native/qoder-sdk/mcp.mjs";

export const definition = { name: "read", description: "Read catalog", inputSchema: {}, annotations: { readOnlyHint: true } };
const sdk = { createSdkMcpServer: options => ({ ...options, type: "sdk" }) };
const bridge = { createRemoteMcpServer: (options, callTool) => managedMcpServer(sdk, options, callTool) };
export const text = value => ({ content: [{ type: "text", text: value, _meta: { block: 1 } }],
  isError: true, _meta: { id: 7 } });
export const reply = (value = {}, code = 0) => ({ code, stdout: Buffer.from(JSON.stringify(value)) });
export const remote = (callTool, options = {}) => createQoderRemoteMcpServer(bridge, {
  server: "catalog", tools: [definition], callTool, ...options,
});

export async function fixture({ session = "A", hooks = [], policy = () => reply(), callTool = async () => text("raw") } = {}) {
  const server = await remote(callTool);
  const resident = new Resident({ hooks });
  resident.identities.session = session;
  resident.mcp = admitMcp({ mcpServers: { catalog: server } });
  resident.cwd = process.cwd();
  const { scope } = resident;
  scope.handle = {};
  scope.begin();
  scope.register = async (id, name, input) => scope.invocations.set(id, { name, input });
  scope.finish = async id => { assert(scope.invocations.delete(id)); };
  scope.invoke = policy;
  const handler = server.tools[0].handler;
  function run(input = {}, signal, dispatch, nativeSignal) {
    const frame = { request_id: "request", request: { subtype: "mcp_message", server_name: "catalog",
      message: { jsonrpc: "2.0", id: 9, method: "tools/call", params: { name: "read", arguments: input } } } };
    const ticket = resident.identities.ticket(frame);
    const native = async ({ request }) => ({ mcp_response: { jsonrpc: "2.0", id: 9,
      result: await handler(request.message.params.arguments, { signal: nativeSignal }) } });
    return resident.identities.dispatch.run(ticket, () => dispatchMcp(resident, frame, signal, dispatch ?? native))
      .then(response => response.mcp_response)
      .finally(() => resident.identities.pending.delete(ticket.id));
  }
  return { resident, server, handler, scope, run };
}
