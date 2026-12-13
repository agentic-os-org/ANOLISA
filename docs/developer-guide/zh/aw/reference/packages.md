# 包安装与恢复参考

[English](../../../en/aw/reference/packages.md)

本页面向打包、部署与自动化维护，说明本地 Provider 扩展的安装、包数据库结构与故障恢复流程。
首次交互式安装见[安装指南](../../../../user-guide/zh/aw/installation.md)。

## 安装本地包

`aw install` 仅接受包含 `package.json`（声明 `provider.protocol: aw-provider/v1alpha2`）和 `payload/` 的本地已解压 Provider 包，拒绝 `manifest.json`、AW core 与普通后端包。

前提条件：
- Linux 文件系统支持 `O_TMPFILE`、硬链接、原子重命名和目录持久同步。
- `--bundle` 与 `--prefix` 均为绝对路径（单文件 `<= 1 GiB`，单 prefix 总量 `<= 4 GiB` 且最多 `32,767` 个文件）。

1. 在 `user` scope 下预览、安装、校验并卸载（root 管理的安装须同时使用 `sudo` 和显式 `--scope system`，同一 prefix 保持统一 scope）：

```bash
aw install --bundle /absolute/unpacked-bundle --prefix "$AW_PREFIX" --scope user --dry-run
aw install --bundle /absolute/unpacked-bundle --prefix "$AW_PREFIX" --scope user
aw list --installed --prefix "$AW_PREFIX" --json
aw doctor --prefix "$AW_PREFIX" --json
aw uninstall --prefix "$AW_PREFIX" --scope user --yes
```

2. 核对退出码与输出：
   - 受阻计划退出码为 `1`（人类模式将阻碍打印到 stderr 且 stdout 为空；`--json` 在失败信封内保留完整计划）。
   - 升级 Provider 时安装到新 prefix（拒绝原地替换）。
   - 由 RPM 或 Makefile 安装的 Provider 无需 AW 包记录，直接在 `transport.argv` 写绝对路径即可。构建方式见[构建说明](../../../../../contribute/zh/aw/building.md)。

## 数据库与文件归属

| Scope | 包数据库路径 |
| --- | --- |
| `user`（默认） | `$XDG_STATE_HOME/aw/packages`（默认 `$HOME/.local/state/aw/packages`） |
| `system` | `/var/lib/aw/packages` |

- 仅使用 `sudo` 不会切换为 `system` scope。
- `installed.json` 记录包清单与文件归属；`transactions/` 保存未完成事务；`<prefix>/.local-packages/installation.json` 记录数据库位置；`<prefix>/.local-install.lock` 保护 prefix 写入。
- 包数据库独立于 AW 运行时 `state_dir`，不导入 RPM 归属或历史回执。

## 故障恢复

| 现象 | 处理动作 |
| --- | --- |
| `needs_recovery`（事务中断） | 暂停所有包写入，按原 scope 执行 `aw recover --json`（system scope 用 `sudo aw recover --scope system --json`）。 |
| Payload 文件被修改或缺失 | 运行 `aw doctor --prefix "$AW_PREFIX" --json` 查看 `result.report.issues`，先用 `--keep-changed --dry-run` 预览，再用 `--keep-changed --yes` 执行。 |
| `package_in_use` 或 `plan_blocked` | 停止占用文件的 AW 进程或处理反向依赖后重试。 |

### 中断事务恢复（`aw recover`）

```bash
aw recover --json
sudo aw recover --scope system --json
```

若数据库已提交，`aw recover` 完成后续清理；若未提交，则回滚并恢复旧文件与记录。保留报告的冲突或备份文件直至排查完成。

### Payload 漂移恢复（`--keep-changed`）

1. 先执行 `aw uninstall --prefix "$AW_PREFIX" --scope user --keep-changed --dry-run` 预览保留路径，再将 `--dry-run` 替换为 `--yes` 执行。
2. 核对保留路径：人类输出以 `KEEP PATH`（预览）和 `KEPT PATH`（移除后）标识；`--json` 列在 `result.plan.preserved` / `result.preserved`。
3. 保留文件转为用户管理，不会进入删除或回滚；重装到同一 prefix 前需移走冲突路径，或改用新 prefix。

最后一个包卸载后，空登记、定位文件与锁保留（prefix 缺失时自动重建）。详见[运行维护](../../../../user-guide/zh/aw/operations.md#升级与卸载)、[CLI 自动化](cli.md)与[包管理设计](../../../../../src/aw/docs/design/zh/packaging/package-management.md)。
