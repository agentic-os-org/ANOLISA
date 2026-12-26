# Provider 开发与分发

[English](../../../en/aw/providers/index.md)

使用 `aw-provider/v1alpha2` stdio JSON 协议，即可在任意语言中开发、挂接并独立分发 AW Provider，无需链接 Rust crate 或检出 ANOLISA 仓库。
每个方法以一次性进程执行：从 stdin 读取单条 UTF-8 JSON 请求，向 stdout 输出单条 UTF-8 JSON 响应（放行和策略 `block` 均退出 `0`；仅执行失败返回非零退出码）。

## 目录与职责

```text
ANOLISA/
├── src/aw/crates/           # AW 通用框架
│   └── aw-provider/         # 通用协议与准入
└── providers/               # 各实现独立 workspace
    ├── agent-sec-core/
    ├── tokenless/
    └── ws-ckpt/
```

- 组件 owner 负责 Provider 的代码、测试、依赖与发布。
- OS 发行方负责选择兼容版本、校验来源并交付安装包与升级路径。
- 现有内置二进制保留名称 `aw-provider-sec-core`、`aw-provider-tokenless` 和 `aw-provider-ws-ckpt`。详见[架构边界](../../../../../src/aw/docs/design/zh/architecture-boundaries.md)。

## 构建并挂接独立 Provider

### 1. 编写三方法最小 Provider

将以下脚本保存为 `/absolute/path/to/my-provider.py` 并执行 `chmod 755 /absolute/path/to/my-provider.py`，实现 `describe`、`validate_config` 与 `invoke`：

```python
#!/usr/bin/env python3
import json
import sys


def valid_config(cfg):
    return (
        isinstance(cfg, dict)
        and isinstance(cfg.get("blocked_tools"), list)
        and all(isinstance(name, str) for name in cfg["blocked_tools"])
    )


def main():
    req = json.load(sys.stdin)
    reply = {
        "api_version": "aw-provider/v1alpha2",
        "request_id": req["request_id"],
        "status": "ok",
    }
    method = req["method"]

    if method == "describe":
        reply["operations"] = [
            {
                "name": "check",
                "events": ["tool.before", "tool.after"],
                "effects": ["observe", "block"],
            }
        ]
    elif method == "validate_config":
        if not valid_config(req.get("config")):
            reply.update(status="error", error_code="invalid_config")
    elif method == "invoke":
        cfg = req.get("config")
        if req.get("operation") != "check" or not valid_config(cfg):
            reply.update(status="error", error_code="invalid_operation_or_config")
        else:
            tool = req["event"]["tool"]["native_name"]
            blocked = req["event"]["name"] == "tool.before" and tool in cfg["blocked_tools"]
            reply["input_digest"] = req["input_digest"]
            reply["effects"] = (
                [{"type": "block", "reason_code": "tool_policy"}]
                if blocked and "block" in req["allowed_effects"]
                else []
            )
    else:
        reply.update(status="error", error_code="unsupported_method")

    json.dump(reply, sys.stdout)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
```

### 2. 脱离 AW 本地冒烟测试

通过管道发送 `describe` 与 `validate_config` 请求，确认退出码为 `0` 且 stdout 返回 `"status": "ok"`：

```bash
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"req-1"}' \
  | /usr/bin/python3 /absolute/path/to/my-provider.py
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"req-2","config":{"blocked_tools":["Bash"]}}' \
  | /usr/bin/python3 /absolute/path/to/my-provider.py
```

### 3. 在 `aw.yaml` 中挂接并验证

1. 在 `aw.yaml` 中声明 `protocol: aw-provider/v1alpha2`、`transport.argv` 与事件步骤：

```yaml
apiVersion: aw/v1alpha1
kind: AWConfiguration
metadata:
  name: custom-provider-demo
spec:
  daemon:
    startup: on_demand
    endpoint: auto
    state_dir: /absolute/path/to/aw-state
  execution:
    guarantee: native_hook
    default_event_budget_ms: 5000
  audit:
    enabled: true
    payload: metadata_only
  agents:
    qoder:
      adapter: qoder
      argv: [/absolute/path/to/qodercli]
  providers:
    my-policy:
      protocol: aw-provider/v1alpha2
      transport:
        type: stdio
        location: agent
        argv: [/usr/bin/python3, /absolute/path/to/my-provider.py]
      timeout_ms: 1000
      max_output_bytes: 65536
      config:
        blocked_tools: ["Bash"]
  events:
    tool.before:
      enabled: true
      required: true
      steps:
        - id: check-blocked-tools
          provider: my-policy
          operation: check
          effects: [observe, block]
          on_error: block
```

2. 校验配置并在真实 Agent（或按[接入教程](../integration.md)）上验证放行、阻断与故障处理：

```bash
aw config validate --config /absolute/path/to/aw.yaml
aw run --config /absolute/path/to/aw.yaml --agent qoder
```

   确认 `aw config validate` 输出 `configuration valid`。

### 4. 独立部署

通过自有渠道发布可执行文件并在 `transport.argv` 填写安装后的绝对路径（不要求 AW 包安装记录），或可选打包为本地 `aw install --bundle` 扩展（见[包管理参考](../reference/packages.md)）。随 Provider 说明后端凭据、socket 与数据目录。

### 用同一份短策略验证仓外 Provider

参考 [stdio 一致性测试](../../../../../src/aw/crates/aw-cli/tests/short_policy/provider_conformance.rs)。
示例使用 Python SDK、接入模拟 Pi 宿主的 AW Pi Adapter 和本地工具，无需模型或一方 Provider 后端。
在 Linux 上安装 Rust、Python 3.11+ 和 Node.js 22+。进入仓库根目录，运行以下命令。

```bash
cargo test --manifest-path src/aw/Cargo.toml -p aw-cli --locked --test short_policy provider_conformance::
```

1. 按[清单 Schema](../../../../../src/aw/crates/aw-config/schemas/provider-capabilities-v1alpha1.schema.json)
   编写 `share/aw/providers/NAME/capabilities.json`，将其放入本地扩展包。
   安装后运行 `aw list --installed --capabilities --provider NAME --json`。
   核对公开绑定，确认输出省略 `config` 和 `mode_config`。
2. 为两个目标绑定同一个已安装 Provider 及其清单。在一份 `aw/v1alpha2` 策略中，
   用 `enforce` 启用 `tool.before` 检查和 `tool.after` 结果替换。切换目标时保持策略和 Provider 不变。
3. 在工具内部为各目标统计执行次数。确认放行时执行一次并返回改写后的结果，拒绝时执行零次。
4. 对缺少 `withhold_result` 的入口运行 `aw config descriptor`，检查同一份策略。
   确认准入检查在工具执行前拒绝该失败处理动作。

### 常见 Provider 接入模式

| 场景模式 | 常用事件与效果 | 参考 |
| --- | --- | --- |
| 安全 / 规则检查 | `input.submit` 或 `tool.before` 使用 `observe`、`block` | [sec-core](sec-core.md) · [policy.rs](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/examples/policy.rs) |
| 命令改写与输出压缩 | `tool.before` 使用 `replace_input`；`tool.after` 使用 `replace_result` | [Tokenless](tokenless.md) |
| 快照 / 审计观测 | `tool.before`、`tool.after` 或 `compact.before` 使用 `observe` | [Provider 协议](protocol.md) · [只读展示](views.md) |

完整请求/响应 Schema、预算、错误码与准入规则见 [Provider 协议](protocol.md)。

## 贡献仓内实现

将实现提交到 `providers/<provider>/`，附维护人、来源、许可证、双语 README、接入 AW 门禁的离线测试，以及（Rust）符合 [check_layout.py](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/scripts/check_layout.py) 的独立 workspace。详见 [providers/README_zh.md](../../../../../providers/README_zh.md)。

从仓库根目录构建与测试一方 Provider：

```bash
cargo build --locked --manifest-path providers/agent-sec-core/Cargo.toml
cargo test --locked --manifest-path providers/agent-sec-core/Cargo.toml
cargo build --locked --manifest-path providers/tokenless/Cargo.toml
cargo test --locked --manifest-path providers/tokenless/Cargo.toml
cargo build --locked --manifest-path providers/ws-ckpt/Cargo.toml
cargo test --locked --manifest-path providers/ws-ckpt/Cargo.toml
```

构建独立 `core`、`sec-core`、`tokenless`、`ws-ckpt` 归档：

```bash
make -C distribution aw-packages VERSION=0.3.2 COMPONENTS='core sec-core tokenless ws-ckpt' OUTPUT="$PWD/target/aw-packages"
```

说明：仓内 Rust workspace 当前引用本地 AW crate（Tokenless 组合测试另依赖 `sec-core` 桥接库），仓外独立 Rust 构建将在后续 SDK 发布后开放。
