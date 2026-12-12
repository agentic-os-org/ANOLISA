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
