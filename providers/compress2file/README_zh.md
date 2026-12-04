# compress2file

[English](README.md)

这是一个可复制到仓外的 Linux 标准输入输出 Provider。它只依赖 Python 3.11 及以上的标准库，每次收到 `compact.before` 时向文件追加一行 JSON。示例由 AW 维护者维护，采用 Apache-2.0 许可，需单独部署。

## 运行示例

使用同一检出构建的 AW CLI 和支持压缩回调的 Python SDK。在仓库根目录运行以下命令，使用默认 Cargo 产物目录。

```bash
cargo build --locked --manifest-path src/aw/Cargo.toml -p aw-cli
export PYTHONPATH="$PWD/src/aw/sdk/python/src"
out=$(mktemp -d)
python3 providers/compress2file/demo.py "$out/attempts.jsonl" \
  --aw "$PWD/src/aw/target/debug/aw" --include-context
cat "$out/attempts.jsonl"
```

示例启动临时 AW 服务，在应用替换本地示例历史之前通过 SDK 投递原文，随后停止服务。无需模型、Tokenless 或 sec-core。文件应包含 `Keep the blue notebook.`，范围为 `history`。去掉 `--include-context` 后仅记录元数据，`context` 为 null。原生框架可能只提供选段（`selected`）或仅有元数据。

历史可能包含私密内容。使用可信私有目录中新建的文件，或当前用户拥有、权限为 0600 且无其他硬链接的普通文件。使用完毕后删除输出文件。

## 定制自己的策略

[aw.yaml](aw.yaml) 选择 `save_context: best_effort`，[capabilities.json](capabilities.json) 将能力绑定到观察操作。在部署文件中为 `compress2file` 设置 `aw-provider/v1alpha2`、Python 和脚本的绝对路径，以及私有配置 `config.path` 的绝对路径。仅在允许该 Provider 接收正文时，在部署绑定上设置 `include_compaction_context: true`。完整配置见 [demo.py](demo.py)。删除短策略中的能力并重启应用即可停用。

修改 [provider.py](provider.py) 的 `append_event` 可以定制存储逻辑。示例未查到本次新增记录时会报错退出。通过根实例、会话、绑定代次和压缩 ID 关联重复投递。同一会话新开任务时，任务 ID 可能变化。写入可能失败或晚于摘要完成，观察者无法否决压缩，也无法确认历史已提交。独立测试命令如下。

```bash
python3 -m unittest discover -s providers/compress2file/tests
```
