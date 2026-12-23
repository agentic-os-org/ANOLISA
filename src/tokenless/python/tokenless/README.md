# anolisa-tokenless

Self-contained CPython SDK for the BeforeModel, PreTool, PostTool, and marker-authorized Retrieve
lifecycle operations.

The package is built from the ANOLISA monorepo and supports CPython 3.11 or later on the platform
targeted by its wheel. The wheel bundles the `tokenless` executable that runs rewritten commands;
no Tokenless binary is required on `PATH`. See the
[Tokenless Python SDK guide](https://github.com/agentic-os-org/ANOLISA/blob/main/docs/developer-guide/en/sdk/tokenless/index.md)
for source-build prerequisites, lifecycle contracts, configuration, and runnable examples. This
package is the framework-neutral SDK layer. The same-version `anolisa-tokenless-agentscope` package
builds the AgentScope-specific layer on top; its detailed attachment steps are in the
[AgentScope SDK integration guide](https://github.com/agentic-os-org/ANOLISA/blob/main/docs/developer-guide/en/sdk/tokenless/agentscope.md).
The [Tokenless component README](https://github.com/agentic-os-org/ANOLISA/blob/main/src/tokenless/README.md)
provides the CLI, adapter, and source-build overview.

```python
import asyncio
import json

from anolisa_tokenless import (
    Attribution,
    ContentOrigin,
    OutputOptimization,
    PostToolCapabilities,
    PostToolRequest,
    RecoveryMethod,
    ResultKind,
    TokenlessConfig,
    TokenlessSdk,
    ToolResultStatus,
)


async def main() -> None:
    sdk = TokenlessSdk(
        TokenlessConfig(
            data_dir="/absolute/path/to/tokenless-data",
            rtk_enabled=False,
        )
    )
    original = json.dumps({"items": list(range(300))})
    result = await sdk.post_tool(
        PostToolRequest(
            result_kind=ResultKind.TOOL,
            tool_name="api",
            content=original,
            status=ToolResultStatus.SUCCESS,
            content_origin=ContentOrigin.API_RESPONSE,
            output_optimization=OutputOptimization.NONE,
            capabilities=PostToolCapabilities(True, RecoveryMethod(), True),
            attribution=Attribution("my-agent", "session-42", "tool-7"),
        )
    )
    print(result.output)


asyncio.run(main())
```

Declare `RecoveryMethod.shell()` only when the Agent can run `tokenless retrieve HASH` through
its existing shell tool. For a registered static Tool, use `RecoveryMethod.tool(actual_name)`;
the output then instructs the model to call that Tool with `hash_or_marker=HASH`. The default
`RecoveryMethod()` permits only candidates that need no retrieval. Schema recovery requires
the static Tool method. Historical angle-bracket markers remain readable, but new output uses
optional `If needed` instructions.

`PreToolCapabilities.post_tool_replacement` (`PostToolReplacementCapability`) defaults to
`FULL_RETRIEVABLE` and `PostToolRequest` optional v2 fields (`exit_code`, `stderr`,
`original_command`, `cwd`) default to `None` (omitted on the wire when default). Passing
`exit_code` on `ToolResultStatus.ERROR` opts into Level E1/E2 error-log compression, and
`original_command` is checked alongside `command` against `exclude_commands`; `stderr` and
`cwd` are currently reserved fields accepted by Core for wire compatibility and not yet
consumed (leave them `None` to avoid serializing no-op fields). Upgrade Core before or
together with callers that populate non-default v2 fields, as Core rejects unknown request
fields. `TokenlessConfig.rtk_rollout` (`RtkRolloutConfig` / `DomainRolloutMode`)
and `TokenlessConfig.exclude_commands` inherit `~/.tokenless/config.json` and
`TOKENLESS_RTK_ROLLOUT` / `TOKENLESS_EXCLUDE_COMMANDS` defaults, applying explicit overrides
consistently across `pre_tool` and in-process `post_tool`.

The public `TokenlessStats` client provides typed, read-only status, summary, recent-record,
record-detail, structured-diff, and session-comparison queries over the Runtime's `stats.db`.
Token counts are estimates and only operations with positive savings are recorded. Record details
and detailed diffs can contain sensitive stored tool content. Read-only describes the API surface:
opening the client follows CLI initialization and may create or migrate `stats.db`, so the data
directory must be writable. `limit=None` for summary or comparison reads at most the newest 10,000
records. Session and tool-use diffs also read at most the newest 10,000 matching records;
comparisons should pass a dry-run session before an active Tokenless session.


`TokenlessStats.summary()` exposes the same reporting boundary through
`summary.summary_scope` (`StatsSummaryScope`). Its `records_selected` and
`records_total` counts include dry-run rows; `complete` indicates whether the
window covers every stored row. When incomplete, the optional retrieval/net
fields in `summary.attribution` are `None`, while gross savings still cover
only selected active records. Retrieval-query failures also remain best-effort
and omit those optional fields. An older native backend may omit scope metadata,
in which case `summary_scope` is `None`.
