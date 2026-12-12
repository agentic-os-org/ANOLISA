# 用 Hermes 验证挂载的插件

在 Linux 的 `src/skillfs` 目录按需运行此测试。需要支持 `[[packages]]`
的构建、Python 3.11 或更高版本、可用的 FUSE 3 环境（含 `fusermount3`
和 `/dev/fuse`），并允许在挂载目录中执行文件。使用单独的 Hermes 检出和
指定版本自带的 `uv.lock`。仅准备依赖时需要联网。

```sh
cargo build --locked -p skillfs
work=$(mktemp -d)
git clone https://github.com/NousResearch/hermes-agent.git "$work/hermes"
git -C "$work/hermes" checkout --detach 9514d354ca47267c4c2c08dc639dd8f9331abc5d
uv sync --project "$work/hermes" --frozen --no-dev --extra mcp
export PATH="$work/hermes/.venv/bin:$PATH"
python3 tests/plugin/plugin_test.py
```

默认验证 `target/debug/skillfs`，也可通过 `SKILLFS_BIN` 指定其他构建。
测试使用临时 Hermes 0.21.0 配置，通过符号链接直接加载挂载的 `reports` 包。
本地模型桩让 `hermes chat --oneshot` 调用一次 `lookup`，无需 API 密钥。

成功时输出 `Hermes read the mounted report and called lookup.`。测试检查
Skill 发现、非法服务诊断、同包其他服务启动失败时的可用性、stdio 消息、
包路径和包外数据目录。退出时自动卸载并删除临时配置。`$work` 中的检出
可留作后续验证。

## 对比 Shell 与原生调用

使用同时支持包挂载和 `skillfs tools` 的构建。在上面的终端中准备一次
可选的 Linux mcpfs 后端。构建需要当前稳定版 Rust 工具链、C 编译器、
pkg-config 和 OpenSSL 开发头文件。生成的工具脚本依赖 Bash。

```sh
git clone https://github.com/openai/mcpfs.git "$work/mcpfs"
git -C "$work/mcpfs" checkout --detach 48b359f59fb58b7d679594d42dadaa205fd2e62c
cargo +stable build --locked --manifest-path "$work/mcpfs/Cargo.toml" -p mcpfs-fusefs
export PATH="$work/mcpfs/target/debug:$PATH"
python3 tests/plugin/plugin_test.py --with-tools
```

离线测试先运行 Hermes，再通过 mcpfs 从同一挂载包启动所选服务。
两个消费者分别使用自己的数据目录。测试比对 Skill 内容、工具名、参数、
路径和结果，成功时输出 `Shell and Hermes results match.`。同包其他服务
启动失败后，正常工具仍须可用。查看 `--help` 时工具调用次数应为零。
