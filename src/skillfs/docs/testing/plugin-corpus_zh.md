# 用公开 Agent Plugins 验证 SkillFS

[English](plugin-corpus.md)

使用固定版本的 Agent Plugins 1.0.0 插件包验证 SkillFS 构建。测试读取包内文件，不启动包内的 MCP 服务。

## 运行测试

准备 Linux、Python 3.11 或更高版本、GNU tar 和支持插件包的 SkillFS 构建。在 `src/skillfs` 目录执行以下命令。默认使用 `target/debug/skillfs`。如需测试其他二进制文件，设置 `SKILLFS_BIN`。

1. 构建 SkillFS。使用本地 `reports` 样本检查测试程序。

   ```sh
   cargo build --locked -p skillfs
   python3 tests/plugin/test_corpus.py
   ```

2. 使用 curl 从 GitHub 下载缺失的归档。请选择个人专用的缓存目录，为缓存和临时文件预留 1 GiB 空间。

   ```sh
   cache="$HOME/.cache/skillfs/plugin-corpus"
   python3 tests/plugin/corpus.py --cache "$cache" --fetch
   ```

   测试程序校验每个归档和包目录树，再将 `skillfs validate --package` 的结果与[锁定清单](../../tests/plugin/corpus.lock.toml)对比。每行 `PASS` 显示包、版本和组件数量。省略 `--fetch` 即可只使用本地缓存。

3. 如需验证挂载视图，先确认 FUSE 3、`/dev/fuse` 和 `fusermount3` 可用。添加 `--mount` 执行离线测试。

   ```sh
   python3 tests/plugin/corpus.py --cache "$cache" --mount
   ```

   测试比较挂载前后的清单、README 和包含有效服务的 MCP 配置文件内容。逐个对比投影和包内的 Skill，再核对 `skillfs explain` 返回的包 ID、来源和版本。每个包测试结束后自动卸载。

两次回放均应输出 `Passed 24 packages, 386 Skills, 15 MCP servers.`，统计包含一致性测试样本。如需验证本地工具调用，请参阅 [Hermes 测试](plugin-consumers_zh.md)。

## 排查差异

清单中有 20 个包含可移植组件的公开快照。其中 9 个仅含 Skill，3 个仅含 MCP 服务，8 个两者兼有。另有 2 个不含有效可移植组件的公开快照和 2 个验证故障隔离的一致性测试样本。请同时保留 `github/awesome-copilot` 的源码和发布快照，两者提供的组件不同。

每行 `FAIL` 显示包名和失败原因。测试程序继续检查其余包，最后汇总失败和通过的包数。只要有一个包失败，退出码即为 1。

归档缺失或校验失败时，测试程序将该归档中的所有包标记为失败，继续检查下一个归档。替换缓存前，先核对固定版本和 SHA-256。目录树 ID 对应导出的目录，可能与原仓库的目录树 ID 不同。

如果校验结果有差异，请对照清单检查 Skill 名称、服务名称和传输类型，以及各项诊断的级别、路径和 JSON 指针。清单省略的列表表示空列表。更新预期结果前，逐项核查差异。
