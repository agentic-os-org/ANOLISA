# 本地服务演示

[English](../../en/aw/local-service.md)

无需 Agent 账号或模型密钥，通过本地 AW daemon 和合成工具事件验证 Unix socket 通信与审计记录。

## 运行本地服务演示

1. 在 `src/aw` 目录编译 `aw` 和示例策略 Provider，然后在临时状态目录中以前台方式启动服务：

```bash
cargo build --locked -p aw-cli --bin aw
cargo build --locked -p aw-provider --example policy
AW_DEMO_ROOT="$(mktemp -d "$PWD/target/aw-demo.XXXXXX")"
printf 'Socket: %s\n' "$AW_DEMO_ROOT/state/aw.sock"
target/debug/aw service serve --config crates/aw-service/examples/aw.yaml \
  --state-dir "$AW_DEMO_ROOT/state"
```

2. 在 `src/aw` 打开第二个终端，将 `AW_DEMO_SOCKET` 设为上一步打印的绝对 socket 路径，检查服务状态并运行合成事件客户端：

```bash
AW_DEMO_SOCKET=/absolute/socket/path/printed/above
target/debug/aw service status --socket "$AW_DEMO_SOCKET"
cargo run --locked -p aw-service --example local -- "$AW_DEMO_SOCKET"
```

   确认客户端依次放行 `read_demo`、阻断 `delete_demo`、观察 `tool.after`，并输出审计键（不启动任何原生 Agent 或真实工具）。

3. 将 `AUDIT_KEY` 替换为输出的准备记录键或事件 ID 以查询审计详情，然后停止服务：

```bash
printf '%s\n' '{"method":"audit","key":"AUDIT_KEY"}' | \
  target/debug/aw request --socket "$AW_DEMO_SOCKET"
target/debug/aw service stop --socket "$AW_DEMO_SOCKET"
```

   注意：`"terminal": false` 表示尚无终结记录（操作可能仍在运行或已中断）；切勿将超时调用作为新步骤重放。

4. 等终端 1 中的前台服务退出后，删除临时演示目录：

```bash
rm -r -- "$AW_DEMO_ROOT"
```

## Socket 回收与并发

| 条件 | 行为与处理 |
| --- | --- |
| 正常关闭 | 删除 `aw.sock` 与 `io.sock`，保留审计 journal。 |
| 强制退出 / 崩溃 | 在原私有状态目录重启。直接启动与 `on_demand` 启动在持有私有服务锁的前提下，自动回收拒绝连接、同用户且权限 `0600` 的旧 socket 并保留审计历史（中断事件不重放）。`external` 模式由服务属主重启。 |
| 存在活跃监听、锁被占用或条目不安全 | AW 拒绝替换 socket。 |
| 切换端点报 `recorded_service_busy` | 原服务在恢复期间仍持有服务锁；等待恢复完成并停止原服务后再切换。 |

完整配置字段见[配置参考](configuration.md)，底层 JSON 线协议见[本地服务合同](../../../../src/aw/docs/design/zh/runtime/local-service.md)，安全扫描与工具输出压缩见[使用 sec-core](../../../user-guide/zh/aw/security.md)与[使用 Tokenless](../../../user-guide/zh/aw/tokenless.md)。
