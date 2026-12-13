# Agent and SDK integration

[中文版](../../zh/aw/native-agents.md)

Select your application's framework below to find its verified baseline, startup mode, and integration limits.
SDK applications must call the documented AW factories explicitly.

`aw config validate` verifies schema and field relationships offline.
`aw run` resolves the installed framework, records its version, and checks native registration (plugin and SDK bridges require readiness receipts; Qoder CLI uses native command Hooks). Missing interfaces or incompatible callbacks fail at launch or execution.
Re-run [native behavior validation](validation.md) whenever you upgrade a framework dependency.

| Integration | Verified baseline | Entrypoint |
| --- | --- | --- |
| [Qoder CLI](agents/qoder.md) | `1.1.64` | CLI |
| [Codex CLI](agents/codex.md) | `0.163.0`, `0.166.0` | Local TUI / `exec` / `app-server` stdio |
| [Qoder SDK](agents/qoder-sdk.md) | `1.0.56` / Worker `1.1.78` | Node.js worker |
| [OpenClaw](agents/openclaw.md) | `2026.9.6` | Gateway |
| [DeepSeek Harness](agents/deepseek-harness.md) | `0.2.1-rc.5` | Headless CLI (profile selection open) |
| [QwenPaw](agents/qwenpaw.md) | `2.2.2.post1` / AgentScope `2.0.10` | App/API |
| [Hermes](agents/hermes.md) | `952c941e`; `0.23.1` (`3b421578588243f920886e6fe79a6faa87ea026e`) | Local chat; AW-launched CLI with internal Gateway on `0.23.1` |
| [AgentScope SDK](agents/agentscope.md) | `2.0.6` | Python worker |
| [Pi SDK](agents/pi.md) | `0.84.2`–`1.5.2` (24 published pairs) | Node.js worker |
| [Claude SDK](agents/claude-sdk.md) | `0.2.88` / CLI `2.1.161` | Python worker |

## Next steps

- Compare Hook, Skill, MCP, and policy-update coverage in the [Capability support matrix](../../../user-guide/en/aw/capabilities.md).
- Test a shared policy locally with the [Integration tutorial](integration.md), then confirm real adoption with [Native behavior validation](validation.md).
- For long-running workers, read [Resident SDKs](deployment/resident.md) and [Services and containers](deployment/lifecycle.md).
