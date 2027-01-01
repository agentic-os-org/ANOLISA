# 配置编辑命令

[English](../../../en/aw/reference/configuration-editor.md)

使用 `aw config` 编辑命令在已有 YAML/JSON 文件中原子增删 Provider、事件、步骤与原生来源引用。
编辑前先退出所有使用该文件的 Agent 并停止本地服务（或在受支持的空闲实例上通过[策略更新](../deployment/policy-updates.md)应用修改）。

脚本仍可直接调用 `aw/v1alpha1` 编辑命令（`aw config add-*`、`aw config remove-*` 和 `aw config native-sources`）。上级命令帮助、Shell 补全和公开命令清单均省略这些入口。在具体命令后加 `--help` 可查看选项。输出格式和其他隐藏入口见 [CLI 自动化参考](cli.md)。

## 命令

| 命令 | 动作 |
| --- | --- |
| `aw config show --config ABS_FILE` | 以 JSON 打印完整工作配置（含私有配置值） |
| `aw config show --config ABS_FILE --provider NAME` | 打印单个 Provider |
| `aw config show --config ABS_FILE --event EVENT [--id ID]` | 打印单个事件或事件内单个步骤 |
| `aw config add-provider --config ABS_FILE --name NAME --definition FILE` | 添加完整 Provider 定义 |
| `aw config remove-provider --config ABS_FILE --name NAME` | 删除未被任何步骤引用的 Provider |
| `aw config add-event --config ABS_FILE --event EVENT --definition FILE` | 添加完整事件定义 |
| `aw config add-hook --config ABS_FILE --event EVENT --definition FILE` | 追加单个步骤（`id` 来自定义文件） |
| `aw config remove-hook --config ABS_FILE --event EVENT --id ID` | 删除指定事件内的单个步骤 |
| `aw config add-native-source --config ABS_FILE --agent TARGET --definition FILE` | 追加 AW 管理的原生来源描述 |
| `aw config remove-native-source --config ABS_FILE --agent TARGET --id ID` | 删除来源描述并保留原生文件 |
| `aw config native-sources --config ABS_FILE --agent TARGET` | 打印脱敏后的来源类别与顺序，不加载原文件 |

### 文件安全与幂等规则

- `--config` 须为当前用户所有、无符号链接的绝对路径，文件与父目录均不可被组或其他用户写入（拒绝硬链接、特殊权限和扩展 ACL，要求 Linux `procfs`）。
- 定义文件仅包含单个 YAML/JSON 对象（`<= 4 MiB`，嵌套深度 `<= 32`）。
- 重复添加完全一致的定义或删除不存在的条目不改动文件；同名不同定义报冲突；删除 Provider 前须先移除引用它的步骤。
- 每条命令独立原子重写文件（不保留注释与原排版，编辑前请先备份）。详见[配置编辑合同](../../../../../src/aw/docs/design/zh/configuration/configuration-editing.md)。

## 给空配置添加规则

前提条件：已完成[安装](../../../../user-guide/zh/aw/installation.md)（保留 `AW_HOME`、`AW_PREFIX`、`AW_QODER`）并安装 Python 3。

1. 创建私有演示目录与空 Qoder 配置：

```bash
export AW_DEMO="$(mktemp -d "$AW_HOME/hook-demo.XXXXXX")"
aw config init --prefix "$AW_PREFIX" \
  --config "$AW_DEMO/aw-core.yaml" --state-dir "$AW_DEMO/state" --qoder "$AW_QODER"
```

2. 编写布尔脚本与定义文件、设为权限 `600`、执行编辑并校验：

```bash
cat > "$AW_DEMO/check-tool.py" <<'PYTHON'
import json
import sys

event = json.load(sys.stdin)
print(json.dumps("AW_DENY_TEST" in json.dumps(event["tool"]["input"], ensure_ascii=False)))
PYTHON
cat > "$AW_DEMO/provider.yaml" <<YAML
transport:
  type: stdio
  location: agent
  argv: [/usr/bin/python3, "$AW_DEMO/check-tool.py"]
timeout_ms: 1000
max_output_bytes: 32
YAML
cat > "$AW_DEMO/event.yaml" <<'YAML'
enabled: true
required: true
steps: []
YAML
cat > "$AW_DEMO/hook.yaml" <<'YAML'
id: check-marker
provider: company
effects: [block]
reason_code: demo_marker_denied
on_error: block
YAML
chmod 600 "$AW_DEMO/check-tool.py" "$AW_DEMO/provider.yaml" "$AW_DEMO/event.yaml" "$AW_DEMO/hook.yaml"
"$AW_PREFIX/bin/aw" config add-provider --config "$AW_DEMO/aw-core.yaml" \
  --name company --definition "$AW_DEMO/provider.yaml"
"$AW_PREFIX/bin/aw" config add-event --config "$AW_DEMO/aw-core.yaml" \
  --event tool.before --definition "$AW_DEMO/event.yaml"
"$AW_PREFIX/bin/aw" config add-hook --config "$AW_DEMO/aw-core.yaml" \
  --event tool.before --definition "$AW_DEMO/hook.yaml"
"$AW_PREFIX/bin/aw" config show --config "$AW_DEMO/aw-core.yaml" \
  --event tool.before --id check-marker
"$AW_PREFIX/bin/aw" config validate --config "$AW_DEMO/aw-core.yaml"
```

   确认 `aw config validate` 输出 `configuration valid`。

3. 启动 Qoder，确认 `AW_OK` 放行且 `AW_DENY_TEST` 被阻断，随后停止服务并删除 `$AW_DEMO`：

```bash
aw run --config "$AW_DEMO/aw-core.yaml" --agent qoder
aw service stop --config "$AW_DEMO/aw-core.yaml"
rm -r -- "$AW_DEMO"
```

## 原生配置来源

`spec.agents.<target>.native_config.sources` 为嵌入式 Adapter 记录有序原生来源引用：

- 必填字段：`id`（同目标内唯一）、`kind`（`file`、`environment`、`argument` 或 `discovery`）、`scope`、`reference`（路径或查找键；凭据留在原文件）。可选字段：`base_dir`。
- 编辑器不打开原生文件，保持声明顺序、拒绝同 ID 冲突；移除最后一项时自动删去 `native_config` 段（降级到旧 AW 前须从所有目标移除该段）。
- 来源引用属于启动设置，`aw config validate --against` 拒绝在策略热更新期间修改。
- `aw config native-sources` 仅打印脱敏后的条目（`native: declared_not_loaded`、`aw: not_admitted`），不改变内置 `aw run` 的来源选择。

以下示例要求 `AW_HOME` 指向私有目录，其中的 `aw.yaml` 为含 `qoder` 目标的 `aw/v1alpha1` 完整配置。请确认 `native-source.json` 文件名和来源 ID `project` 均未使用。

1. 创建权限为 `600` 的来源定义文件，为 `qoder` 目标添加记录并查看结果。

   ```bash
   cat > "$AW_HOME/native-source.json" <<'JSON'
   {"id":"project","kind":"file","scope":"project","reference":"./native.yaml"}
   JSON
   chmod 600 "$AW_HOME/native-source.json"
   aw config add-native-source --config "$AW_HOME/aw.yaml" --agent qoder \
     --definition "$AW_HOME/native-source.json"
   aw config native-sources --config "$AW_HOME/aw.yaml" --agent qoder
   ```

2. 确认 `aw config native-sources` 输出 `declared_not_loaded` / `not_admitted` 及来源序号与类别（不输出原生内容或凭据）。

3. 需要移除引用时执行以下命令（不删除原文件）。

   ```bash
   aw config remove-native-source --config "$AW_HOME/aw.yaml" --agent qoder --id project
   ```

## 接入原生 loader

1. 通过 `aw_adapter::configuration::NativeConfiguration::new(&config, target)?.load(loader)` 将有序引用直接交给原生 loader，原样保留 cwd、环境变量、argv、凭据与原生错误。
2. 返回 `NativeLoad { value, sources }`，包含原生配置值或存活句柄及按原生优先级实际消费的来源列表（含隐式发现项，省略未使用项）。
3. 调用 `LoadedConfiguration<T>::admit(capabilities, provider_evidence)` 执行统一 Provider 准入（状态为 `admitted_not_active`，运行时仍需服务接点确认与代次门禁），并将结果与对应运行代次绑定保留。

`native_configuration` 消费者套件在确定性夹具上覆盖未知字段、来源顺序、动态更新、原生错误、Provider 故障、编辑冲突与脱敏。
