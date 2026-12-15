# 接入外部进程

[English](../../../en/aw/deployment/process-attach.md)

在容器或进程控制器拉起原生进程之后、首个请求到达之前挂接 AW，同时由控制器继续掌握 PID、终端、任务派发与进程退出。

## 支持入口

| 入口 | 挂接支持 |
| --- | --- |
| Qoder `1.1.73` TUI | 输入前通过 `ConfigChange` 确认，请求间隙等待原生 idle-prompt（不适用普通 Qoder CLI 最低版本范围） |
| QwenPaw `2.2.2.post1` / AgentScope `2.0.10` App | 已初始化的独占 profile、监听 loopback HTTP（`127.0.0.1`），支持直调 API |
| Qoder print/headless/SDK；QwenPaw ACP/TUI/desktop | 不支持 PID 挂接；请改用[受管工厂](../agents/qoder-sdk.md) |

## 准备并接入

1. 为每个进程分配独占、规范绝对路径、当前用户所有且权限 `0700` 的 profile 目录。AW 与 Agent 共享用户、PID 与 mount 命名空间（QwenPaw 另需共享 network 命名空间）。
2. 启动原生进程前满足以下要求：
   - **Qoder**：使用默认 `$HOME/.qoder/settings.json`（同用户所有、组/其他不可写的普通文件）；启动时不传 `--settings`、自定义配置根目录或禁用 Hook 参数。
   - **QwenPaw**：在初始进程环境中显式设置绝对 `QWENPAW_WORKING_DIR` 并监听 `127.0.0.1`（同环境其他 App 同样须设显式 profile）。
3. 启动原生进程、记录 `NATIVE_PID`，并暂停首请求派发。
4. 按 [Agent 指南](../native-agents.md)准备 `current.yaml`，再按阶段执行挂接、空闲热更新与断开：

```bash
aw connect --config current.yaml --agent TARGET --pid "$NATIVE_PID"
aw update --config current.yaml --pid "$NATIVE_PID"
aw disconnect --config current.yaml --agent TARGET --pid "$NATIVE_PID"
```

5. 待 `aw connect` 返回实例 ID、策略版本与进程身份后再放行请求。
6. 执行 `aw update` 或 `aw disconnect` 前先暂停派发并等待在途请求完成（`busy` 保留挂接以供重试；成功断开保留原生进程、其他 Hook 与用户配置）。停止外部进程前务必先执行 `aw disconnect`。

## 清理失败

| 故障 | 恢复动作 |
| --- | --- |
| `aw disconnect` 无法确认原生移除 | AW 保留所有权与桥接文件。恢复原生回调、插件 API、已加载但被删除的插件目录或被移动的 Qoder AW 配置组后，重跑同一条 `aw disconnect` 命令。 |
| 安装中途进程被强杀 | 通过 supervisor 停止受影响服务，再手工检查并清理残留暂存文件或未记录绑定（当前无自动崩溃回收器）。 |

完整所有权与移除合同见[策略更新设计](../../../../../src/aw/docs/design/zh/runtime/policy-reload.md)。
