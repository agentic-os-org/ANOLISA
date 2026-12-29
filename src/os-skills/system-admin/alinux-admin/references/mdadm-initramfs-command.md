# mdadm-config.sh 的 initramfs 命令校验

`scripts/mdadm-config.sh` 在合并 `mdadm --detail --scan` 输出后运行 `MDADM_INITRAMFS_CMD`（默认 `dracut -f`）重建 initramfs。命令字符串按空白拆成参数，不经过 shell 展开。

## 空命令的处理

- `MDADM_INITRAMFS_CMD` 只含空格、制表符或换行时，命令中没有任何可执行参数。脚本在读取或改写 `mdadm.conf`、创建备份之前就以状态 1 退出，并在 stderr 输出 `Empty initramfs command`。
- 同样的校验在真正重建 initramfs 之前再次执行，因此即使配置已经写入，也不会出现“报告成功但没有运行任何命令”的情况。
- 未设置或为空字符串时仍使用默认命令 `dracut -f`，与 `--help` 的输出一致。
- `--dry-run` 同样先做这项校验：空命令不会打印合并计划。
- 命令里的 `*`、`?`、`[]` 等字符不会被展开为文件名，参数按拆分结果原样传给命令。
