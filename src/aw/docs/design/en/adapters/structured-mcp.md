# Structured MCP dispatch

[中文版](../../zh/adapters/structured-mcp.md)

The managed SDK boundaries authorize the effective MCP arguments before an
in-process handler or remote `tools/call` runs. Policies use ordinary
`tool.before` and `tool.after` steps and tool selectors. Configure code scanning
and remote authorization as separate steps when both are required. The adapter
adds no implicit Provider invocation.

## QwenPaw 2.2.2.post1 / AgentScope 2.0.10

After AW's `aw-native` plugin has loaded, an application can resolve a connected
native `MCPClient` into guarded tools:

```python
from agentscope.tool import Toolkit
from plugin_aw_native.aw_mcp import managed_mcp_tools

tools = await managed_mcp_tools(client)
toolkit = Toolkit(tools=tools)
```

Give this Toolkit to the Agent assembled by the existing managed Agent factory.
The application owns the native client's connection and close lifecycle.
The helper resolves a fixed tool list; refresh it explicitly when discovery
changes. Dynamic `Toolkit(mcps=[client])` discovery retains its existing native
behavior and does not install this actual-call boundary.

The helper calls the actual `MCPClient.list_tools()` / `get_tool()` implementation,
preserves the full input schema and annotations, and retains native permission
checks. The resident captures the selected tool before PreTool. The MCP tool
compares its descriptor, connection, parsed arguments and active invocation again
immediately before `ClientSession.call_tool()`. Each invocation permits one MCP
call. Missing identity, changed arguments or descriptor, repeated entry, cancelled
or retired ownership fail closed. Stateless clients create their native session
inside the same guarded operation. Stateful clients keep the existing session.

`native.aw_mcp_context` contains `server`, the original MCP `tool`, model-facing
`subject`, `parent_tool_call_id`, the scope-local invocation sequence in
`generation`, and `identity_scope: model_tool`. It derives from the actual native
tool and resident context. A sanitized model-facing name is never parsed back into
a server or tool name. The ordinary resident executes Pre/Post once; the MCP
boundary validates dispatch without invoking either phase again.

Native rendering retains text/media and error status. The complete MCP
`CallToolResult`, including `structuredContent`, `isError`, content blocks and
extension fields, is also retained in `ToolResponse.metadata.aw_mcp_result`.
This envelope passes through the existing lease redactor and Post barrier.
Selected `withhold_result` failures stop delivery and subsequent dispatch.
Cancellation joins the local client call through the native Coordinator;
the remote server owns cancellation and cleanup of its own operation.

## Qoder SDK 1.0.56 / Worker 1.1.78

Ordinary resident Queries use unmodified SDK/Worker files. Public PreToolUse
checks capture the observed input; native Hook and permission rewrites afterward
are outside the final-input guarantee. Policy Post records retain that checked
snapshot. Identity, cancellation and callback retirement remain enforced.

For native in-process SDK servers, the resident delegates model policy callbacks
to the SDK handler boundary. The SDK performs input-schema parsing first. AW then
captures the selected handler and parsed arguments, registers a Query-owned child
invocation, and performs Pre checks. Handler completion releases the SDK waiter
so native output-schema validation and exception conversion can form the final
response. AW applies Post to that response before dispatch returns. The tracked
handler/response barrier retains ownership through cancellation and finalizers;
strict Post closes native transport before delivery. An AW runtime wrapper on
`executeToolHandler` checks the registration actually selected by native dispatch
and pins its callback through Pre admission. Replacing that registration during
pending dispatch rejects the call before handler execution; subsequent requests
can use the new registration. Native schema errors before handler entry retain
their error envelope and Post checks. A closed Query leaves the server reusable.

Use the existing `createSdkMcpServer()` export from AW's managed Qoder bridge.
The factory accepts `parentIdentity: "query"` (default) or `"required"`.
`required` rejects before native server creation because the pinned Worker does
not transmit model-parent identity at its MCP dispatch boundary.

The Worker sender passes `{subtype: "mcp_message", server_name, message}` to the
control channel. `SDKControlMcpMessageRequest` has the same fields, and the SDK
`QueryRunner.processControlRequest()` forwards `message` into the in-process MCP
transport. These contracts establish Query ownership and the actual server,
tool and arguments. They carry no model tool ID. A parent-aware integration needs
a trusted Worker-produced identity at this exact dispatch seam, bound to the
registered native model invocation and generation. Equal arguments, command
spelling and dispatch order cannot supply that evidence.

`native.aw_mcp_context` explicitly reports `identity_scope: query`,
`parent_tool_call_id: null`, `parent_query_id` and the execution `generation`.
AW registers a fresh child invocation, snapshots approved arguments, verifies
native parser dispatch and schema output, and consumes each handler ticket once.
The handler function is captured at factory construction. Native MCP schemas,
annotations, structured errors and multimodal result envelopes retain SDK
semantics. Results are copied before Post so later mutation cannot replace the
checked result. The resident checks cancellation and generation before execution
and delivery, and joins original handler finalizers before retiring its ledger.

For managed tools, native AW policy callbacks delegate to this actual MCP
boundary. Application native Hooks and permissions still run. Each configured
AW phase executes once at the actual call. Unmanaged server/tool contexts keep
normal native policy callbacks. Delegation trusts the pinned Worker's Hook
`mcp_context.server_name` / `tool_name` to identify managed tools; those fields
are native metadata, separate from model-supplied tool arguments. The subsequent
control request must still pass the actual-call identity and argument checks.
Changing this native metadata contract requires revalidating both boundaries.
An installed `resident.executionOwner` wraps
the original handler Promise with a private execution lease and redacts its
complete result before Post; the Query owner supplies and closes that owner.

### Remote clients and result delivery

The [remote factory](../../../../../../docs/developer-guide/en/aw/agents/qoder-sdk.md#remote-mcp-clients)
registers a fixed set of SDK tools on one resident Query. The server key must
match the connected client. Use letters, digits, underscores or hyphens.
Reserve `__` for the separator and do not end the server key with an underscore.
Tool names can also contain periods. AW uses `mcp__<server>__<tool>` as the
subject. The trusted control frame supplies both names separately.

The resident requires a session from the Query's native messages. It records
`session_id`, a fresh child `tool_use_id` and the Query-level `aw_mcp_context`
on both phases. The application binds the HTTP, SSE or `mcporter` callback to
that server and owns its connection and permissions. Register each tool once.
Use separate selectors for any outer Bash policy. Direct Worker connections and
shell commands have no verified inner dispatch. Public Hooks reject mandatory
result withholding at admission.

Factory-created tools report identity in `aw_mcp_context`. The native
`mcp_context` marker remains on pre-parsed SDK callbacks. The managed factory
sends the final checked `tool.before` input through SDK
schema parsing. Only an exact match reaches the callback. A native server
registered outside the factory has already parsed its input. AW rejects a
mandatory rewrite for that server's tools before it acknowledges the Scope.
The final Pre reply can carry a rewrite even if its own step skips the tool.
Denial, loss of that reply, mandatory failure, cancellation or lost ownership before
dispatch prevents the call. After dispatch the client receives cancellation
through its signal. Server-side completion depends on the transport.

For observation, `tool_response` retains the JSON-RPC response. When a selected
writer has one text block and no `structuredContent`, AW exposes the complete
`CallToolResult` to the existing `/content/0/text` projection. The adapter checks
the serialized reply against the original and copies only the approved text.
The RPC ID, `isError`, annotations and metadata stay intact. Multiple blocks,
media, RPC errors and application-readable JSON have no admitted slot.
If the normalized event exceeds 1 MiB with the projection, the adapter drops
the projection and reports its absence to the resident. A mandatory writer
without a projection stops delivery even if the final writer is optional.
A failed `withhold_result` check also stops delivery on that Query.
If all selected writers use `best_effort` with `report`, AW preserves the
envelope and emits a diagnostic without result data.

## Acceptance

`remote-mcp.test.mjs` checks concurrent Query attribution with a loopback HTTP
client. The CLI test `remote_mcp_authorizes_once_and_adopts_checked_slots`
uses the real AW Service with synthetic SDK, Provider and client implementations.
The pinned SDK parser suite verifies rewritten arguments and text delivery.
These tests use no hosted model or live `mcporter` service.

`qwenpaw/native_mcp.py` exercises actual MCP protocol sessions, native Toolkit
parsing and QwenPaw Coordinator behavior: denial with zero server calls, mutation,
parallel ownership, cancellation, complete structured errors and multimedia.
`qwenpaw/native_mcp_service.py` adds real AW scope/Host/Provider calls and checks
that identity and the original envelope reach both phases exactly once.
`qoder_sdk/parser.test.mjs` uses the real pinned SDK parser and MCP server with a
fixture transport for identity, denial, schema, cancellation and generation
checks. The repository native matrix automates hosted Qoder daemon/Hook, reload
and strict Post tests. Hosted managed-MCP allow, denial, strict Post and
cancellation currently have separate manual container evidence recorded in the
PR; they are not scheduled matrix cases. Re-run those four cases on the deployment
candidate, checking native Hook delegation, actual handler entry, private-result
redaction and original finalizer drain. Promoting them into the native matrix
remains follow-up work under #9071.
