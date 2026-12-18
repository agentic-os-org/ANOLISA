# ws-checkpoint

[English](README.md)

基于 btrfs 文件系统的 AI 工作区快照管理系统，为 AI Agent 提供检查点和回滚能力；实际耗时取决于文件系统、工作负载和运行环境。

## 特性

- **写时复制快照** — 利用 btrfs COW 高效创建和回滚快照；实际耗时取决于文件系统与工作负载
- **守护进程架构** — 特权操作封装在 daemon 中，上层调用无需 root 权限
- **Unix Socket IPC** — Bincode 二进制协议，高效通信
- **systemd 服务化** — RPM 一键部署，开机自启
- **快照列表查询** — 支持 table/json 多格式输出
- **快照差异对比** — 查看两个快照间的文件变更
- **运行时状态监控** — 守护进程和工作区健康状态一览
- **后台自动清理** — daemon 内置 auto-cleanup 调度，可按数量或时间维度保留
- **TOML 配置热重载** — `ws-ckpt reload` 重载全局 `config.toml` 和工作区 `policy.toml`；后端及镜像设置需重启 daemon
- **容量与数量阈值告警** — 任一工作区快照数超 1000 或文件系统使用率超 90% 时统一告警

将健康检查间隔设为零会关闭周期诊断；daemon 仍会刷新 advisory 缓存。参见
[CLI 配置](../../docs/user-guide/zh/ws-ckpt/configuration.md#cli-配置)。

通过 OpenClaw 或 Hermes 插件成功回滚后，仅跳过被恢复工作区在本轮结束时的自动检查点，
无论回滚使用工作区 ID 还是注册路径。
其他工作区仍正常创建自动检查点；预览和失败的回滚不会抑制检查点。
两个插件都将跳过记录限定在发起回滚的会话内，其他会话先结束也不会消费该记录。

## 项目结构

```
ws-ckpt/
├── src/                       # Rust Cargo workspace
│   ├── Cargo.toml
│   ├── config.toml.sample     # 默认配置（安装为 /etc/ws-ckpt/config.toml，%config(noreplace)，另附 .sample 参考）
│   ├── crates/
│   │   ├── common/            # 共享类型、IPC 协议编解码
│   │   ├── daemon/            # 守护进程核心逻辑
│   │   └── cli/               # 命令行客户端
│   └── skills/                # OS Skills
├── docs/                      # 项目文档
├── packaging/                 # RPM/raw 规格、服务资源及交付规则
├── build-rpm.sh               # packaging/rpm/build.sh 的兼容入口
└── .gitignore
```

## 快速开始

### 环境要求

- Linux（推荐 Alinux 4）
- btrfs 文件系统
- Rust 1.91+

工作区根目录不能是活跃的挂载点。初始化时会把原目录改名后作为备份，而 `rename(2)` 对
「自身是挂载点」的目录会返回 `EBUSY` —— 最常见的是 in-place 模式的 SkillFS 挂载。执行
`init` 或首次 `checkpoint` 前先卸载（`skillfs stop <PATH>` 或 `fusermount3 -u <PATH>`）。

### 编译

```bash
make build
```

[维护者说明：Raw 打包与 GitHub 构建](../../contribute/zh/ws-ckpt/packaging.md)

### 安装（RPM）

```bash
# 打包
./build-rpm.sh

# 安装
sudo yum install /absolute/path/to/matching-rpms/*.rpm

# 启动服务
sudo systemctl start ws-ckpt
```

RPM 产物位于组件目录的 `rpmbuild/RPMS/<arch>/`，不是 `~/rpmbuild/`。
上面的安装路径应替换为只含本次构建、匹配 version/release 的 RPM 集合目录。

### 基本用法

```bash
# 初始化工作区
ws-ckpt init --workspace ~/my-workspace

# 创建检查点
ws-ckpt checkpoint --workspace ~/my-workspace -s initial -m "initial version"

# 再次修改后创建检查点
ws-ckpt checkpoint --workspace ~/my-workspace -s feature -m "add feature"

# 回滚前预览将恢复的文件变更
ws-ckpt rollback --workspace ~/my-workspace -s initial --preview

# 回滚到指定快照
ws-ckpt rollback --workspace ~/my-workspace -s initial

# 删除快照
ws-ckpt delete --workspace ~/my-workspace -s feature

# 从快照派生一个独立工作区（父目录需存在，目标路径需不存在）
ws-ckpt fork --workspace ~/my-workspace -s initial --destination ~/my-workspace-variant

# 查看工作区的 fork 来源树
ws-ckpt tree --workspace ~/my-workspace-variant
```

`init` 只接受目录路径；相对路径以调用者当前工作目录为基准。`ws-*` 裸名称是
路径，不是注册表 ID。已注册路径会返回 `AlreadyInitialized`，不会再次迁移。

`fork` 创建的工作区拥有独立可写子卷和一个 pinned 的 `fork-initial` 检查点，源工作区
与 fork 的后续写入互不影响。来源记录保存在新工作区的 `fork-origin.json` 中，可用
`tree --all` 查看整棵派生树。详见
[用户指南](../../docs/user-guide/zh/ws-ckpt/cli-reference.md#从快照创建独立工作区)。

### 快照管理

Hermes 的 `ws-ckpt-list` 工具也支持用 `{"limit":20}` 获取一页，再用
`{"limit":20,"cursor":"<next_cursor>"}` 继续。添加 `"reverse":true` 可从最新快照
开始，且每次续页都必须重复该参数。仅在 `next_cursor:null` 时结束；`{}` 仍返回完整表格。
详见[用户指南](../../docs/user-guide/zh/ws-ckpt/framework-integration.md#hermes-快照列表分页)。

```bash
# 列出工作区所有快照
ws-ckpt list --workspace ~/my-workspace

# 以 JSON 格式输出
ws-ckpt list --workspace ~/my-workspace --format json

# 读取单页（按创建时间升序），输出包含 next_cursor
ws-ckpt list --workspace ~/my-workspace --limit 1000 --format json

# 使用不透明游标继续读取
ws-ckpt list --workspace ~/my-workspace --limit 1000 --cursor '<next_cursor>' --format json

# 查看两个快照间的差异
ws-ckpt diff --workspace ~/my-workspace --from msg1-step1 --to msg1-step2

# 查看快照与当前工作区的差异（省略 --to）
ws-ckpt diff --workspace ~/my-workspace --from msg1-step1

# 以 JSON 输出文件变化列表（不包含逐行内容差异）
ws-ckpt diff --workspace ~/my-workspace --from msg1-step1 --format json

# 清理旧快照，保留最近 5 个
ws-ckpt cleanup --workspace ~/my-workspace --keep 5
```

cleanup 中断后，重启会清除普通缺失快照记录，并将恢复孤儿设为 pinned，等待显式删除。
用 `ws-ckpt list -w <workspace> --orphans --format json` 查询，再用
`ws-ckpt delete -w <workspace> -s <complete-id> --force` 删除确认不再需要的快照。
delete 不再接受前缀。缺失的 pinned 快照和 guarded evidence 保留 unavailable 状态；
删除缺失目标返回 `SnapshotNotFound`。请同步升级 CLI 和 daemon。详见[快照恢复](../../docs/user-guide/zh/ws-ckpt/troubleshooting.md#cleanup-中断后的快照恢复)。

### 恢复中断的初始化

恢复确认使用 daemon 解析的工作区和快照数量。若执行前恢复目标或快照集合发生变化，
需要重新确认。使用此确认协议时，请同步更新 CLI 和 daemon。

`ws-ckpt recover -w <workspace> --force` 也能恢复尚未注册的工作区：还原
`.pre-init-bak`，并保留迁移中的子卷供检查。已注册工作区恢复成功时会归档遗留备份，
避免阻断下一次 `init`。若已注册工作区的子卷被外部删除，使用
`ws-ckpt unregister -w <workspace> --force` 解除悬空注册；该操作不恢复数据，
会保留快照和备份。两条命令的 `--force` 都仅跳过交互确认。
详见[恢复说明](../../docs/user-guide/zh/ws-ckpt/troubleshooting.md#恢复中断的初始化与悬空注册)。

### 状态与配置

配置分两层：**全局**（`/etc/ws-ckpt/config.toml`，daemon-wide 默认值）和**局部**（`/var/lib/ws-ckpt/indexes/<ws_id>/policy.toml`，per-workspace 覆盖）。`ws-ckpt config` 子命令的作用域由 scope 决定：

- 不带 scope：打印只读 overview（全局配置 + workspace 覆盖统计），修改类 flag 会被拒绝
- `-g` / `--global` 查看或修改全局配置文件
- `-w <workspace>` / `--workspace <workspace>` 查看或修改单个工作区的 `policy.toml`

`backend.btrfs-loop.img_size` / `config -g --img-size` 接受至少 **5 GiB** 的整数
（默认 30 GiB），修改后需要重启 daemon。配置非法时 daemon 停止启动，不会用默认值
替换其他设置。CLI 在保存前校验更新后的配置，也允许修复旧配置中的数值越界问题。

```bash
# 查看系统状态
ws-ckpt status --workspace ~/my-workspace

# 查看全局配置
ws-ckpt config -g

# 启用周期性 auto-cleanup（全局）
ws-ckpt config -g --enable-auto-cleanup

# 全局保留策略（按数量或时间维度）
ws-ckpt config -g --auto-cleanup-keep 10
ws-ckpt config -g --auto-cleanup-keep 30d

# 单个工作区的覆盖（仅 auto_cleanup / auto_cleanup_keep 可 per-ws 覆盖）
ws-ckpt config -w ~/my-workspace                       # 三栏视图: effective / local / global
ws-ckpt config -w ~/my-workspace --auto-cleanup-keep 5 # 仅这个 ws 保留 5 份
ws-ckpt config -w ~/my-workspace --disable-auto-cleanup
ws-ckpt config -w ~/my-workspace --reset               # 删除局部 policy.toml,沿用全局

# 手工修改 config.toml / policy.toml 后热生效
ws-ckpt reload
```

`config -g` 写入全局配置后会校验 daemon 重载了相同的设置——若有字段不一致会以非零退出并逐项列出。Kubernetes sidecar 部署下 CLI 与 daemon 运行在不同容器，`/etc/ws-ckpt` 必须挂在两容器共享的卷上，否则全局设置无法送达 daemon。

使用 BtrfsBase 时，可设置 `[backend.btrfs-base] btrfs_mount = "/data"`，固定到
已挂载且可写的 btrfs 挂载点；数据位于 `/data/ws-ckpt-data`。后端设置需重启生效。
未指定时，重启沿用持久化挂载点；该挂载不可用就报错。修改此配置会有意切换数据根，
旧快照不再可见，启动可能清除未 pinned 的索引记录；切回不会恢复，残留子卷会作为 pinned 的
恢复孤儿重新出现。修改前请备份状态和数据。
`daemon --mount-path` 仅配置 BtrfsLoop。
详见[存储后端选择](../../docs/user-guide/zh/ws-ckpt/configuration.md#存储后端选择)。

## 命令总览

| 命令 | 说明 |
|------|------|
| `init` | 初始化工作区 |
| `checkpoint` | 创建快照检查点 |
| `rollback` | 预览或回滚到指定快照 |
| `delete` | 删除指定快照；不删除工作区 |
| `list` | 列出工作区所有快照 |
| `diff` | 查看两个快照间的文件变更 |
| `cleanup` | 手动清理旧快照 |
| `status` | 查看守护进程和工作区状态 |
| `config` | 查看概览，或通过 `-g` 修改全局配置、通过 `-w` 修改工作区保留策略 |
| `reload` | 通知 daemon 重新加载 `config.toml` |
| `recover` | 将工作区恢复为普通目录，或还原中断初始化的备份 |
| `unregister` | 仅在子卷丢失时解除注册，保留快照和备份 |
| `plugin` | 安装/卸载 ws-ckpt Agent runtime（openclaw/hermes）插件 |

安装 ws-ckpt 插件需要 OpenClaw >= 2026.4.24，以支持回合结束自动快照。独立安装器无法安全更新工具 allowlist 时会中止安装。卸载时，OpenClaw >= 2026.2.13 且具备安全写入能力即可清理配置。

Hermes 插件启用和禁用调用设有超时，避免运行时无响应导致本地安装或清理一直阻塞；恢复步骤见[插件安装](../../docs/user-guide/zh/ws-ckpt/framework-integration.md#插件安装)。

## 组件

| 组件 | 状态 | 说明 |
|------|------|------|
| Daemon | 基本完成 | 在 root 权限在运行，实际操作文件系统 |
| CLI | 基本完成 | init / checkpoint / rollback / delete / list / diff / cleanup / status / config / plugin |
| plugin | 基本完成 | OpenClaw / Hermes 插件，自动 checkpoint/rollback |
| skills | 已提供 | `src/skills/ws-ckpt/SKILL.md` 通过 CLI 操作，可供支持该格式的 Agent 使用 |

## OpenClaw Skill

ws-ckpt 提供了一个配套 skill 定义，位于 `src/skills/ws-ckpt/SKILL.md`。
它通过 CLI 操作，不限于 OpenClaw；Hermes 安装器在没有插件 bundle 时也可安装此 skill。

如需从源码手动安装，可将目录复制到 OpenClaw skill 路径下：

```bash
cp -r src/skills/ws-ckpt <your-openclaw-skills-dir>/ws-ckpt
```

## 开发

```bash
# 运行测试
cd src
cargo test --workspace

# 代码检查
cargo clippy --workspace -- -D warnings
```

## 文档

- [使用文档](../../docs/user-guide/zh/ws-ckpt/index.md)
- [RPM 打包](docs/RPM-PACKAGING.md)

## License

Licensed under the Apache License, Version 2.0; see [LICENSE](../../LICENSE).

ws-ckpt interacts with the Linux kernel btrfs filesystem (GPL-2.0) solely through the
public system call interface, and invokes `btrfs-progs` (GPL-2.0) exclusively as
independent executable processes. No source code, object code, or header files from any
GPL-licensed component are incorporated, statically linked, or dynamically linked into
ws-ckpt. Such interaction constitutes an independent and separate work within the meaning
of GPL-2.0 Section 2 ("mere aggregation") and imposes no copyleft obligation on ws-ckpt.
