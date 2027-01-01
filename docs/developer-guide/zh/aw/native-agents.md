# Agent 与 SDK 接入

[English](../../en/aw/native-agents.md)

按应用所用框架选择对应指南，查阅已验证基线、启动方式与接入限制。
SDK 应用须显式调用文档指定的 AW 工厂。

`aw config validate` 离线校验配置结构与字段关系。
`aw run` 定位已安装框架、记录版本号并校验原生注册（插件和 SDK bridge 要求就绪回执，Qoder CLI 使用原生命令 Hook）。缺失接口或不兼容回调会在启动或执行阶段直接报错。
升级框架依赖后，请重新执行[原生效果验收](validation.md)。

| 接入框架 | 已验证基线 | 入口 |
| --- | --- | --- |
| [Qoder CLI](agents/qoder.md) | `1.1.64` | CLI |
| [Codex CLI](agents/codex.md) | `0.163.0`、`0.166.0` | 本地 TUI / `exec` / `app-server` stdio |
| [Qoder SDK](agents/qoder-sdk.md) | `1.0.56` / Worker `1.1.78` | Node.js worker |
| [OpenClaw](agents/openclaw.md) | `2026.9.6` | Gateway |
| [DeepSeek Harness](agents/deepseek-harness.md) | `0.2.1-rc.5` | Headless CLI（可选择其他 profile） |
| [QwenPaw](agents/qwenpaw.md) | `2.2.2.post1` / AgentScope `2.0.10` | App/API |
| [Hermes](agents/hermes.md) | `952c941e`；`0.23.1`（`3b421578588243f920886e6fe79a6faa87ea026e`） | 本地 chat；`0.23.1` 的 AW 启动 CLI 与内部 Gateway |
| [AgentScope SDK](agents/agentscope.md) | `2.0.6` | Python worker |
| [Pi SDK](agents/pi.md) | `0.84.2`–`1.5.2`（24 个已发布配对） | Node.js worker |
| [Claude SDK](agents/claude-sdk.md) | `0.2.88` / CLI `2.1.161` | Python worker |

## 下一步

- 对比各框架 Hook、Skill、MCP 与策略热更新支持范围，见[能力支持矩阵](../../../user-guide/zh/aw/capabilities.md)。
- 按[接入教程](integration.md)本地测试共用策略，再用[原生效果验收](validation.md)核验真实采纳。
- 部署长期服务请继续阅读[常驻 SDK](deployment/resident.md)与[服务与容器](deployment/lifecycle.md)。
