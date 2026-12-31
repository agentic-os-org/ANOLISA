# 接入 AgentSight

[English](../../en/aw/observability.md)

AW 将 Agent 运行记录与 AgentSight 查询结果关联，便于查看运行活动与观测缺口。
自动观测支持 Qoder、OpenClaw 与 Hermes；QwenPaw 需使用受限 `--reloadable` 模式（普通 resident QwenPaw 须设为 `evidence.mode: off`）。
AgentSight 独立安装与运行，在 AW 中配置观测不会启动采集器。

## 配置来源

前提条件：
- 已按 [AgentSight 部署指南](../agentsight/deployment.md)启动查询服务。
- 已退出使用 `$HOME/aw/aw.yaml` 的所有 Agent 并停止旧 AW 服务。

> [!IMPORTANT]
> 本机 loopback HTTP（`http://127.0.0.1:<port>`）无需 token。远程服务必须使用 HTTPS，并设置 `token_file` 指向当前用户所有、权限为 `0600` 的普通文件。不要在命令行传递 token，且 `endpoint` 填服务根地址，不附加 `/api`。

1. 在 `$HOME/aw/aw.yaml` 的 `spec.agents.<target>` 下添加 `evidence` 配置块，并将端口改为实际监听端口：

   ```yaml
   evidence:
     mode: auto
     source_id: local-sight
     endpoint: http://127.0.0.1:7396
     query_timeout_ms: 1000
     query_bytes: 1048576
     max_items: 32
     max_bytes: 262144
   ```

   `auto` 模式下，若 AgentSight 不可达，AW 会报告原因，Agent 执行与本地 AW 审计照常进行。当前不支持 `required` 模式。

## 运行与查看

1. 校验配置并启动 Agent：

   ```bash
   aw config validate --config "$HOME/aw/aw.yaml"
   aw run --config "$HOME/aw/aw.yaml" --agent qoder
   ```

   确认启动输出显示来源查询状态与审计 key。

2. 在 Agent 中触发一次工具调用，随后在另一个终端查看服务状态：

   ```bash
   aw service status --config "$HOME/aw/aw.yaml"
   ```

3. 在 JSON 状态中查看原生关联、来源结果与缺口：
   - `ready` 仅表示查询接口可达；采集器是否捕获目标数据及 eBPF 是否可用，请直接检查 AgentSight（刚完成的调用可能略有采集延迟）。

## 停用

1. 退出 Agent 并停止 AW 服务（`aw service stop --config "$HOME/aw/aw.yaml"`）。
2. 将 `evidence.mode` 改为 `off` 或移除 `evidence` 块，校验后重新启动。

停用 AW 观测不会停止独立的 AgentSight 服务。
身份关联、查询上限与嵌入接口详见 [AgentSight 开发参考](../../../developer-guide/zh/aw/agentsight.md)。
