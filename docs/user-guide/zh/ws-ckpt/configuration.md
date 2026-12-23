# 配置 ws-ckpt

[English](../../en/ws-ckpt/configuration.md)

本页介绍 daemon 设置、存储后端选择和工作区保留策略。插件设置见
[Agent 接入](framework-integration.md)；尚未初始化工作区时，请从[快速入门](index.md)开始。

## 配置

### Daemon 配置

daemon 配置文件位于 `/etc/ws-ckpt/config.toml`，为系统级 daemon 进程配置。

`backend.btrfs-loop.img_size` 是以 GiB 为单位的整数（1 GiB = 1024³ 字节），
最小值为 **5**，未配置时默认为 **30**。这是配置策略，不代表通用的 btrfs 安全容量保证。
首次创建仍受百分比上限和宿主可用空间约束。镜像大小修改在下次 daemon 重启时生效，
不会通过 reload 调整。

重启对账 loop 镜像大小时，如果失败发生在现有镜像仍确认处于挂载状态期间（例如缩容卸载前
或在线扩容调整失败），daemon 会记录告警并继续以当前镜像大小启动。如果缩容在卸载镜像之后
失败，或对账失败后挂载缺失、挂载状态无法核验，daemon 会中止启动（fail closed），而不会
在未挂载目录或暴露的下层挂载上继续运行。此时应保留现有镜像文件，查看日志并修复所报告的
原因（见[服务启动失败](troubleshooting.md#服务启动失败)），然后再重启服务。

配置文件非法时 daemon 停止启动，不会用默认值替换其他设置。CLI 在保存前校验
更新后的完整配置，非法更新不会改写原文件。修复旧配置中的越界值而保留其他设置，例如：

```bash
ws-ckpt config -g --img-size 30
```

TOML 语法或字段类型错误仍需手工修正。daemon 未运行时，合法的修正会保存到文件，
但 CLI 可能因无法核验 daemon 配置而以非零退出。重启前修复所有非法字段，并按工作区
及保留历史的实际需求选择镜像容量。

不存在用户侧全局配置文件。插件各自的自动检查点行为在[Agent 接入](framework-integration.md)中单独配置。

### 存储后端选择

如需指定某个原生 btrfs 文件系统，编辑 `/etc/ws-ckpt/config.toml`：

```toml
[backend]
type = "btrfs-base"

[backend.btrfs-base]
btrfs_mount = "/data"
```

`btrfs_mount` 是绝对路径的**挂载点**，不是设备或数据目录。该目录必须已经存在，
在 `/proc/mounts` 中有精确匹配项，文件系统为 btrfs，并以读写方式挂载。
daemon 还会检查实际文件系统类型和只读标志。数据存放在 `/data/ws-ckpt-data`，
不要把此子目录填入配置。指定路径不存在、未挂载、不是 btrfs 或只读都会报错，
即使系统还有其他可用 btrfs 挂载也不会自动替换。

后端类型和存储位置分别选择：

- `[backend] type = "auto"` 沿用 `/var/lib/ws-ckpt/state.json` 中记录的后端类型。
  显式指定 `btrfs-base` 或 `btrfs-loop` 会在重启时覆盖该类型。
- BtrfsBase 的位置优先级为：显式 `btrfs_mount` > 由持久化 `data_root` 推导的挂载点。
  只有新选择后端、没有可恢复的 BtrfsBase 根目录时才检测。首次 `auto` 安装指定
  挂载点也会选用 BtrfsBase；已有 BtrfsLoop 安装在类型仍为 `auto` 时不会因此切换。
- 首次检测按内核挂载表顺序选择第一个可写的物理 btrfs 挂载，排除 loop 设备。
  存在多个候选时，日志列出所有设备、挂载点及最终选择，并建议显式指定。
  检测使用一次读取的挂载表，同一路径有多层挂载时以最后一个精确项为准。
  实时验证失败的候选会按顺序跳过；全部不合格时，首次 `auto` 安装使用 BtrfsLoop。

重启时，记录的 BtrfsBase 挂载点必须仍在原路径挂载。把它移动到其他位置，
不会触发自动寻找新位置。这里识别的是路径，不是文件系统 UUID 或设备：
同一路径改挂另一文件系统，由操作者负责确认。旧 manifest 将数据目录同时写入
两个路径字段的格式仍受支持，恢复依据是 `data_root`。

修改显式挂载点表示有意切换根目录，会警告但不会作为隐式漂移拒绝。
显式切换后端类型同样不会接管旧后端数据。两种情况下，旧快照都不再可见，
启动时的 reconciliation 可能清除 `/var/lib/ws-ckpt/indexes` 中未 pinned 的快照记录。
**切回原位置不会恢复已清除的记录**，消息、创建时间和父子链均会丢失；原位置上仍存在的
快照子卷会作为 pinned 的[恢复孤儿](troubleshooting.md#cleanup-中断后的快照恢复)重新出现，不参与自动清理，
需用 `ws-ckpt list --orphans` 查看并显式删除。有意切换前应停止 daemon，备份 manifest、
索引和快照数据。此设置不会迁移任何数据。

CLI 与 daemon 应使用同一构建版本一同升级；reload 回复包含扩展后的后端配置。
升级或修改后端设置后，执行 `sudo systemctl restart ws-ckpt`。
`ws-ckpt reload` 会提示挂载点配置有变化，但重启前继续使用原根目录。
`ws-ckpt daemon --mount-path` 只配置 BtrfsLoop，不选择 BtrfsBase 文件系统。
配置格式错误或无法读取 `state.json` 会中止启动，不会默默使用默认后端。
应先修复配置或恢复原挂载和状态，再重试；删除 manifest 会重新选择后端，不是恢复步骤。

### CLI 配置

配置分两层：**全局**（`/etc/ws-ckpt/config.toml`，daemon-wide 默认值）与**局部**（per-workspace `policy.toml` 覆盖）。`ws-ckpt config` 不带 scope 时打印只读概览；`-g` 查看/修改全局；`-w` 仅可覆盖 `auto_cleanup` 与 `auto_cleanup_keep`，其余字段（interval / image / health check）为 daemon-wide，只能通过 `-g` 设置；`-w <workspace> --reset` 删除该工作区的覆盖，回退到沿用全局。

加载合法的全局配置后，`ws-ckpt reload` 会尝试重载所有工作区策略。任一策略加载失败时，命令会在应用合法的全局配置和其他工作区策略后逐项列出失败并以非零状态退出。失败的工作区保留当前内存策略；`ws-ckpt config -w <workspace>` 会警告该保留视图可能与 `policy.toml` 不同。修复文件后重新执行 `ws-ckpt reload`，或执行 `ws-ckpt config -w <workspace> --reset` 丢弃该覆盖。

正常关停时，daemon 会完成已经开始写盘的工作区策略更新或重置。
如果客户端没有收到响应，请在重启后先检查工作区策略，再决定是否重试。

设置 `ws-ckpt config -g --health-check-interval 0` 会关闭周期健康诊断。daemon 仍以
默认的 300 秒间隔刷新 advisory 缓存，并在工作区或全局配置变更后刷新。CLI 告警为尽力而为：在尚无完整样本或上次成功
样本超过 600 秒时，CLI 会跳过告警。

```bash
# 启用自动清理，保留 7 天内的检查点
ws-ckpt config -w /home/user/projects/my-project --enable-auto-cleanup --auto-cleanup-keep 7d

# 全局配置
ws-ckpt config -g --enable-auto-cleanup --auto-cleanup-keep 20
```

Count 和 Age 保留策略只作用于未 pinned 且没有 guarded checkpoint evidence 的快照。
自动清理会保留仍带有 guarded evidence 的检查点。

全局配置文件的读取方是 daemon，因此 `config -g` 不止于写文件：写入 `/etc/ws-ckpt/config.toml` 后，它会请求 daemon 重载，并把 daemon 实际加载到的配置与刚写入的逐项比对。只要有任何不一致，命令会列出每个差异字段并以非零退出，而不是报成功。如果连接在收到回复前断开，本地配置文件已经保存。命令会以非零状态退出，提示无法确认 daemon 是否已加载这些设置。

这一点在 Kubernetes sidecar 部署中尤其重要：CLI（app 容器）与 daemon 运行在不同容器、各自独立的文件系统里。需把 `/etc/ws-ckpt` 挂到两容器共享的卷上（`emptyDir` 即可）；否则 CLI 写入的配置可能无法送达 daemon，daemon 仍使用自己看到的配置（没有配置文件时使用内置默认值）。CLI 检测到差异会报错并以非零退出，本地文件仍已保存。修复共享卷后重新执行配置命令，并确认成功。随附的 `k8s-sidecar-example.yaml` 已经接好了这个共享卷。

[返回快速入门](index.md)
