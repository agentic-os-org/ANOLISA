# compress2file

[English](README.md)

`compress2file` 是 Linux 上可复制到仓外运行的 Python 3.11+ stdio Provider 示例，每次收到 `compact.before` 回调时向文件追加一行 JSON。
它只依赖 Python 标准库，不需要模型、Tokenless 或 sec-core 后端。
AW 发行包不会安装本目录；开发自定义压缩前观察者时可直接复制使用。

## 运行示例

前提条件：Linux 主机、仓库指定的 Rust 工具链，以及 Python 3.11+。

> [!WARNING]
> 传入 `--include-context` 时，输出文件包含私密对话历史。请写入可信私有目录中的新建文件，或当前用户拥有、权限为 `0600` 且无其他硬链接的普通文件，验证后及时删除。

在仓库根目录依次执行以下步骤（使用默认 Cargo 目标目录）：

1. 从当前检出构建 `aw`。

   ```bash
   cargo build --locked --manifest-path src/aw/Cargo.toml -p aw-cli
   ```

2. 开启上下文记录运行示例，并查看输出内容。

   ```bash
   export PYTHONPATH="$PWD/src/aw/sdk/python/src"
   out=$(mktemp -d)
   python3 providers/compress2file/demo.py "$out/attempts.jsonl" \
     --aw "$PWD/src/aw/target/debug/aw" --include-context
   cat "$out/attempts.jsonl"
   ```

3. 确认输出的 JSON 行包含 `Keep the blue notebook.` 且 `"scope"` 为 `"history"`。

示例会自动启动临时 AW 服务，在本地替换历史前投递示例对话、校验写入记录并停止服务。
去掉 `--include-context` 则只记录元数据（`"context": null`）。原生框架可能只提供选段（`"scope": "selected"`）或仅提供元数据。

4. 验证完成后删除临时目录。

   ```bash
   rm -rf "$out"
   ```

## 定制与部署

1. 参考 [aw.yaml](aw.yaml)（`save_context: best_effort`）与 [capabilities.json](capabilities.json)。
2. 在部署文件中（完整写法见 [demo.py](demo.py)）通过 `aw-provider/v1alpha2` 绑定 `compress2file`，为 Python、`provider.py` 和私有 `config.path` 均填写绝对路径。
3. 仅在明确允许该 Provider 读取正文时，在该 Provider 绑定上设置 `include_compaction_context: true`。
4. 修改 [provider.py](provider.py) 中的 `append_event` 以替换存储实现。
5. 修改后运行独立单元测试。

   ```bash
   python3 -m unittest discover -s providers/compress2file/tests
   ```

   确认 `unittest` 输出 `OK`。

6. 需要停用时，从策略文件移除 `save_context` 并重启应用。

### 投递语义

- 通过根实例、会话、绑定代次和压缩 ID 关联重复投递；同一会话新开作用域时，任务 ID 可能变化。
- 写入可能失败或晚于原生摘要完成；观察者无法否决压缩，也不能确认历史已提交。

本目录由 AW 维护者按 [Apache-2.0](../../LICENSE) 许可证维护。
