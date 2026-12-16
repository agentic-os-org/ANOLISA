# AW 开发者指南

[English](../../en/aw/index.md)

本指南面向在 Linux 上将 AW 接入应用、部署常驻 worker 或开发自定义 Provider 的开发者。
首次安装与日常使用请先阅读[用户手册](../../../user-guide/zh/aw/index.md)。

## 选择切入点

| 目标 | 推荐入口 |
| --- | --- |
| 本地跑通允许、阻断和故障校验 | [接入教程](integration.md) |
| 接入受支持的 CLI 或框架 Agent | [Agent / SDK 接入](native-agents.md) |
| 接入自研 Python 或 Node.js 应用 | [双语言 Runtime SDK 包](deployment/native-sdk.md) · [Python SDK](deployment/python-sdk.md) |
| 编写或挂接自定义 Provider 与规则 | [Provider 开发](providers/index.md) · [自定义 Hook](providers/hooks.md) |
| 部署常驻服务或策略热更新 | [独立实例](deployment/independent-instances.md) · [策略更新](deployment/policy-updates.md) |

## 接入应用与规则

- [接入教程](integration.md) — 用布尔脚本在本地验证允许、阻断和故障行为。
- [Agent / SDK 接入](native-agents.md) — 各框架已验证版本、工厂与启动模式。
- [双语言 Runtime SDK 包](deployment/native-sdk.md) — 核心包与可选适配包、`LanguageSource`、Descriptor 与协作 PID 挂接。
- [Python SDK](deployment/python-sdk.md) — `anolisa-aw-sdk`、`aw_sdk.sources`、QwenPaw 与 Claude Worker 接入。
- [Provider 开发](providers/index.md) — `aw-provider/v1alpha2` 三方法最小骨架、`aw.yaml` 挂接、`sec-core`、`Tokenless` 与只读视图。
- [自定义 Hook](providers/hooks.md) — 布尔脚本与原生命令。

## 部署与验证

- [独立实例](deployment/independent-instances.md) — 业务自管进程的原生准备、Ready 确认、策略更新与释放。
- [常驻 SDK](deployment/resident.md) — 任务工厂、受管 MCP 与客户端清理。
- [服务与容器](deployment/lifecycle.md) — 持久化、退出宽限、升级与并发预算。
- [策略更新](deployment/policy-updates.md) — 预热、排空、激活与故障恢复。
- [外部进程接入](deployment/process-attach.md) — 首请求前挂接与安全断开。
- [原生效果验收](validation.md) — 端到端核验工具结果与审计证据。
- [本地服务演示](local-service.md) — 无需模型即可检查 socket 通信与审计记录。

## 按需查阅

[配置字段](configuration.md) · [配置编辑](reference/configuration-editor.md) · [CLI 自动化](reference/cli.md) · [包管理](reference/packages.md) · [AgentSight](agentsight.md)

修改 AW 源码请遵循[贡献指南](../../../../src/aw/CONTRIBUTING_zh.md)。
架构决策与协议不变量集中在[设计索引](../../../../src/aw/docs/design/zh/README.md)。
