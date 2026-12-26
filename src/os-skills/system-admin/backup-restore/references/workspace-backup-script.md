# 工作区自动备份脚本

`scripts/workspace_backup.sh` 将工作区打包为带时间戳的 tar.gz，并在校验通过后才清理超过保留期的旧备份。

## 用法

```bash
SOURCE=/path/to/project \
DEST=/backups/workspace \
KEEP_DAYS=14 \
bash scripts/workspace_backup.sh
```

可用环境变量：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SOURCE` | `/path/to/project` | 要备份的工作区目录 |
| `DEST` | `/backups/workspace` | 备份输出目录 |
| `KEEP_DAYS` | `14` | 保留天数，超过后由 `find -mtime` 清理 |
| `BACKUP_PREFIX` | `workspace` | 归档文件名前缀 |

## 失败行为

- 归档文件不存在或为空时，脚本以非零状态退出，不执行清理。
- `tar -tzf` 校验失败时，脚本以非零状态退出，不执行清理。
- `tar` 创建、空间检查或清理命令失败时，`ERR` trap 输出失败行号并以原状态退出。
- 只有新归档通过校验后，才会删除超过 `KEEP_DAYS` 的旧归档。

## 定时任务

```bash
crontab -e
# 每天凌晨 2 点执行备份
0 2 * * * SOURCE=/path/to/project DEST=/backups/workspace /path/to/workspace_backup.sh >> /var/log/workspace_backup.log 2>&1
```
