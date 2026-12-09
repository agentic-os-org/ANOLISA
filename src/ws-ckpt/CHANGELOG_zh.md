# 更新日志

[English](CHANGELOG.md)

## 0.7.6

### Changed
- OpenClaw 插件安装要求 OpenClaw >= 2026.4.24；安装时授予会话 Hook 权限，并在重启前核对运行中的 gateway (#11982)
- 工作区恢复拒绝含软链接的父路径，以及恢复期间父路径或暂存目录发生变化的情况 (#11599)
- guarded rollback 容量满时回收已被取代的成功回执，保护未完成、结果未知及当前 generation 的回执；回执缺失不代表回滚未执行 (#11839)

### Fixed
- daemon 的 seccomp 限制现在覆盖所有既有 daemon 线程 (#11280)
- 独立的 `-w .` 和 `-w ..` 现在按 CLI 调用者的物理工作目录解析 (#11316)
- diff 与回滚预览现在列出被 reflink 拷贝覆盖的文件；预览后发生此类写入导致 diff 变化时，guarded rollback 会拒绝执行 (#11838)
- OpenClaw 配置的工作区未就绪时，默认快照、回滚、预览和删除请求会被拒绝，自动快照也会跳过。工作区初始化支持已注册 ID；并发配置更新返回可重试错误，避免使用过期工作区 (#10840)
- OpenClaw 切换工作区时清除旧绑定及快照缓存；初始化失败或仍在进行时，list、diff 和 status 报告默认工作区未就绪 (#11888)
- 删除其他工作区的快照时保留 OpenClaw 当前工作区的快照缓存；后续缓存查询失败不再将已成功的删除报告为失败 (#12033)
- 同步或移除 OpenClaw、Hermes 定时计划时，保留同工作区的自定义快照 cron 任务 (#11323)
- OpenClaw 按请求顺序应用 cron 更新，避免工作区迁移覆盖后续计划或重新创建已关闭的任务 (#11805)
- 定时快照现在转义工作区路径中的 `%`。`%` 前紧跟反斜杠的路径拒绝添加计划，但仍可移除计划；含换行或 `%` 的计划会被拒绝。旧版本已安装的未转义 `%` 任务仍需手动清理 (#11837)
- OpenClaw 读取配置遇到权限或 I/O 错误时保留原配置文件 (#11753)
- Hermes 现在尊重 `"false"` 等带引号的 `autoCheckpoint` 关闭值 (#11431)
- Hermes 回合结束快照的消息限定到来源会话；消息缺失或已消费时使用既有的默认回合说明 (#11778)

## 0.7.5

### Fixed

- `auto_cleanup_interval_secs` 配置过大时，自动清理不再提前执行
- `ws-ckpt init` 与回滚现在能发现运行在工作区子目录 bind mount 里的进程
- `ws-ckpt rollback --preview` 收到非预期 daemon 回复时报错，不再报告成功 (#10915)
- `ws-ckpt recover` 无法记录注销步骤时报错退出 (#10928)
- loop 镜像调整大小失败时 daemon 拒绝启动，不再把快照写入未挂载目录
- 拷贝稀疏磁盘镜像不再写满磁盘并报 ENOSPC (#11071)
- btrfs 输出大量诊断信息时，`ws-ckpt diff` 不再卡住 (#10547)
- `ws-ckpt recover` 中途中断后工作区链接保持完好，可直接重试 (#10748)
- `ws-ckpt config` 写入失败不再清空已有配置文件 (#10837)
- checkpoint 失败不再让工作区指向未记录的快照
- umount 循环后的恢复指引给出真正生效的挂载点 (#11186)
- daemon 无法建立 IPC 监听时报错退出并给出 socket 路径，不再空转存活 (#10911)
- `ws-ckpt list --orphans` 不再把复用已清理 ID 的新快照列为孤儿
- daemon 未确认新配置时，`ws-ckpt config -g` 报错退出 (#11319)

## 0.7.4

### Changed

- RPM 构建现在要求 Rust >= 1.91 (#10379)

### Fixed

- `ws-ckpt rollback --guarded --json` 身份阶段拒绝时透传 daemon 的拒绝码与消息，不再统一报 `PreflightFailed` (#10563)
- 迁移旧索引时，若发生 I/O 错误或新状态保存失败，daemon 会停止启动；legacy `index.json` 仅在新状态保存成功后删除 (#10643)
- 原子写入不再跟随或覆盖残留的 `.tmp` 符号链接 (#10642)
- Hermes 与 OpenClaw cron 对账支持包含撇号的工作区路径，避免重复或孤儿 crontab 条目 (#10469)

## 0.7.3

### Added

- 新增 `ws-ckpt rollback --json`，以机器可读的 JSON 输出回滚与预览结果；新增 `ws-ckpt rollback --guarded --json`，提供 guarded 回滚协议：兼容性检查、精确预览、确认后执行与持久化结果查询；guarded 结果查询也接受合法的历史快照 ID (#10233)
- 新增 `ws-ckpt diff --format json`，返回文件级变更与耗时秒数；省略 `--to` 时与当前工作区比较 (#9368)

### Fixed

- `ws-ckpt list` 表格字段、`ws-ckpt status` 工作区行与命令回执中的控制字符和反斜杠现在会被转义，每个条目保持单行显示；JSON 输出保留原始值 (#9987)
- `ws-ckpt checkpoint` 现在会在任何工作区变更之前拒绝包含控制字符的快照 ID；历史 ID 仍可通过 diff、回滚预览、回滚与删除使用 (#9987)

## 0.7.2

### Changed

- 递归监听不再跟随工作区内部的目录软链接；软链接目标中的写入仅由注册在该目标目录上的工作区检测 (#9988)

### Fixed

- 修复回滚时每个被监听目录都会泄漏一个 inotify 监听的问题；回滚现在会在切换前释放旧目录树的监听，无法解绑时在切换前失败 (#9988, #9986)

## 0.7.1

### Changed

- 文档：补充说明将 `btrfs-base.btrfs_mount` 切回原根不会恢复已清除的快照记录；原根上仍存在的子卷会以 pinned 的 recovered orphan 身份重新纳入，需用 `list --orphans` 查看并显式删除 (#9856, #9784)
- 文档：更新 RPM 打包指南，说明拆包后的文件归属和 `/usr/bin` 可执行文件路径，并区分 RPM 安装与默认使用 `/usr/local/bin` 的源码安装布局 (#9863)

### Fixed

- 修复 OpenClaw cron 定时快照硬编码 `/usr/local/bin/ws-ckpt` 导致 RPM 安装后执行失败的问题；从插件 PATH 查找实际安装的 `ws-ckpt`（包括 RPM 的 `/usr/bin/ws-ckpt`），并保留跨版本升级稳定的 launcher 符号链接路径 (#9892)
- 修复非映射 `plugins.ws-ckpt` 段导致 Hermes 插件初始化失败的问题；无效段现在回退到默认配置和环境变量覆盖 (#9770)
- Hermes 回滚后的自动快照抑制限定到执行回滚的会话；宿主不提供会话身份时不再登记抑制状态 (#9860)
- 执行回滚前拒绝 Hermes 的空白或 null `preview` 值，以及 OpenClaw 的非布尔 `preview` 值 (#9796)
- 两个插件均拒绝带小数部分、布尔或字符串类型的回滚深度；仍接受值为正整数的 JSON 数字 (#9792)
- `make install` 和 `make install-plugins` 不再将 Hermes 的 `tests/` 和 `.coverage` 安装到运行时目录 (#9838)
- 修复多个写入者重叠时，一个文件关闭便误报静默的问题；观察到活动或重新启用监听后，需重新满足 200 ms 静默间隔 (#9756)
- 拒绝受到递归监听注册影响的静默窗口，避免将延迟送达的文件事件误判为无活动 (#8494)
- Hermes 快照消息在原有 80 字符限制内保留截断标记 (#9595)

## 0.7.0

### Added

- Hermes `ws-ckpt-list` 新增 `limit` 和 `cursor` 分页参数 (#8874)
- 健康提示采用缓存采样；`health-check-interval=0` 关闭周期诊断，但保留提示采样；采样未完成或过期时省略提示 (#8774)
- Skill 支持无需宿主插件的每回合快照、cron 定时快照与保留策略；由模型编排，不保证生命周期 Hook 必然执行 (#9465)

### Changed

- **BREAKING** `make install` 改为安装预构建文件，不再构建或激活；新增 `install-core`、`install-plugins` 和 `install-skills` 选择性安装目标 (#9222)
- **BREAKING** `make install` 默认使用 `AWPRJ=anolisa`；传入 `AWPRJ=` 可保留独立布局 (#9462)
- RPM 可执行文件从 `/usr/local/bin` 迁至 `/usr/bin` (#9222)
- 独立包不再携带 ANOLISA 组件发现契约；新 raw 包要求 ANOLISA ≥ 0.3.21 (#9222, #9351)
- 提升长快照历史的游标分页性能 (#8881)

### Fixed

- 多工作区共享单个 inotify 实例；ws-ckpt 和 cosh checkpoint 状态新增监听覆盖缺失与队列溢出信息 (#7592)
- RPM 回退到拆包前版本时保留服务启用与运行状态 (#9472)
- legacy IPC 边界拒绝不安全的快照 ID (#7593)
- 重新挂载前清理空闲 loop 关联，对短暂设备持有执行有界重试 (#9385, #9471)
- btrfs-loop `img_size` 最低为 5 GiB；配置无效时启动失败，不再回退到默认配置；旧值可通过 `ws-ckpt config -g --img-size <GiB>` 修正 (#9400)
- 修复超出可表示范围的 `auto_cleanup_keep` 时间导致周期清理停止的问题；此类策略保留所有快照 (#9399)
- 正确使用 `btrfs-base.btrfs_mount`，并在重启后复用持久化原生存储根目录；挂载变更需重启，不迁移数据 (#8943)
- 正确解析 Hermes rollback 的字符串 `preview`，避免误执行真实回滚 (#9527)
- 回滚后的自动快照抑制限定到目标工作区与会话 (#8866)
- Hermes 插件激活和停用命令增加超时边界；失败或超时不再阻塞本地安装或清理 (#8998)
- Hermes 工作区及 cron 配置保存成功后才生效 (#3618)
- OpenClaw cwd 检查解析工作区软链接路径 (#4768)
- 修正 Skill 的 rollback 父链说明：`-n 1` 选择 HEAD，`-n 2` 选择其父节点；撤销已完成回合应选择该回合快照的父节点 (#9465)
- 修正 cosh-ng 参考文档中的 ws-ckpt IPC 枚举索引、payload 字段与客户端镜像兼容说明，协议编码不变 (#9466)

## [0.6.1] - 未发布

### Changed

- 可通过独立 RPM 安装运行时、宿主集成与 Skill。
- Skill 和宿主插件迁至 ANOLISA 的共享资源目录。

## 0.6.0

### Added

- 新增 ws-ckpt 的 CI 预构建包 (#7106)
- 快照列表支持分页 (#3451)
- 新增中断清理操作的协调恢复 (#3450)

### Changed

- 恢复英文版 ws-ckpt README 缺失章节 (#6157)
- 补充 ops-log 记录写入器的测试覆盖 (#3738)

### Fixed

- 完善启动期回滚恢复：恢复回滚 head、完成中断的回滚、限制 daemon 重复重启 (#8570)
- 修复父代链存在环时不终止的问题 (#8467)
- 清理遗留的配置临时文件 (#3764)
- 将 openclaw CLI 捕获上限提升至 1 MiB 以上 (#4040)
- 存储压力下阻止 btrfs 创建 (#7888)
- 加固 cron 锁：写入前要求持锁、锁移除归属持有者 (#8273, #3755)
- 记录恢复索引保存失败日志 (#3605)
- 复用已生成的 checkpoint 标识符 (#4780)
- 将确认提示翻译为英文 (#3930)
- 隔离返回的 schedule 数组 (#4674)
- 拒绝 cron 插值值中的换行符 (#6774)
- 快照前先解析元数据 (#6956)
- 双插件拒绝 cwd 位于工作区内的更新并暴露 init 失败 (#6216, #6217)
- 加固 diff 快照处理：隔离临时快照、保留转义路径、拒绝畸形快照列表 (#6198, #3558, #5695)
- 回滚后重新挂载写 watcher (#5054)
- 保留工作区元数据 (#6930)
- 将清理计数限制在 u32 范围内 (#3808)

## 0.5.0

### Added

- 统一 workspace 路径身份，init 时拒绝冲突的别名注册
- init/unregister 被中断的 workspace 在 daemon 重启后自动恢复
- 新增 cosh-ng 受管任务使用的 guarded rollback V2 协议与 evidence wire variants，cosh-ng 需要 ws-ckpt daemon 0.5.0 及以上

### Changed

- OpenClaw 工具白名单改由 OpenClaw config CLI 管理，要求 OpenClaw 2026.2.13 及以上 (#3221)
- `/etc/ws-ckpt/config.toml` 以 RPM `%config(noreplace)` 打包：升级保留管理员修改、新默认值落为 `.rpmnew`；卸载时修改过的配置保留为 `.rpmsave`，重装后需手动恢复 (#3070)

### Fixed

- 修复空 workspace 不生成快照的问题
- 修复 workspace 目录被外部替换后操作仍静默成功的问题，现在快速失败并提示 recover (#3059)
- 修复 `recover --all` 部分失败时仍返回成功的问题 (#3069)
- 修复 recover 失败时 `rpm -e` 连带清掉最后一份快照的问题 (#3069)
- 修复磁盘空间紧张时 checkpoint 失败的问题，自动回收已删除子卷 (#3053)
- 修复并发 init 同一 workspace 的竞态问题
- 修复 raw 安装布局下的 adapter 发现问题
- 修复 OpenClaw 插件安装时未校验 CLI 能力支持的问题 (#3116)

## 0.4.5

### Added

- 新增中英双语的 sidecar 部署指南 (#2965)

### Fixed

- 修复所有 loop 设备被占用时的间歇性 bootstrap 失败 (#2965)
- sidecar preStop 的 loop 清理改为仅处理 ws-ckpt 自身的设备 (#2965)

## 0.4.4

### Added

- 新增受保护的 checkpoint 协议，快照创建按存储身份围栏，崩溃后状态仍可校验

### Fixed

- 修复回滚被中断后重启丢失状态，无法判定的候选文件予以保留而非删除
- 修复 `config --global` 校验 daemon 是否实际加载所写配置 (#2813)
- 修复 sidecar 部署指南遗漏全局配置所需的 `/etc/ws-ckpt` 共享卷 (#2813)
- 修复错误提示覆盖容器化部署与 daemon 挂载命名空间场景 (#2807, #2814)

## 0.4.3

### Added

- 新增 k8s sidecar 容器化部署支持 (#2034)

### Fixed

- 修复 daemon 在持续 checkpoint 负载下内存无限增长，最终导致 OOM (#2554)
- 修复 loop device 后端在并发 IO 下 checkpoint 延迟，至多降低至原来的 1/5 (#2523)
- 修复 bootstrap 失败后遗留孤儿镜像和 loop device，并在启动失败时输出明确的错误信息而非静默退出 (#1956)
- 修复 workspace 路径已被挂载时 init 返回 EBUSY 无提示，改为拒绝并给出清晰的错误信息 (#1798)
- 补充 RPM 组件身份声明，使 anolisa-cli 可自动发现 ws-ckpt 适配器 (#2568)

## 0.4.2

### Added
- 新增 ops 日志写入的遥测门控 (#1509)

### Fixed
- 修复中断 init 后遗留的 `.pre-init-bak` 自动恢复 (#1601)

## 0.4.1

### Added

- 新增 rollback 后跳过自动 checkpoint (#1263)

### Fixed

- 修复 config 更新后的工作区同步 (#1263)
- 修复 crontab 条目中 ws-ckpt 的绝对路径处理 (#1263)
- 变更 rollback -n 偏移量，直接传递 numAncestors (#1263)

## 0.4.0

### Changed

- **不兼容** checkpoint `-i`/`--id` 参数更名为 `-s`/`--snapshot` 作为主参数；`-i` 保留为隐藏别名，未来版本可能移除 (#1064)

### Added

- 新增插件安装/卸载子命令 (#1005)
- 新增 component.toml 用于 anolisa-cli 适配器发现 (#1005)
- 新增 rollback 预览功能，支持 --preview 参数 (#1103)
- 新增每次 CLI 操作后的耗时显示 (#1075)
- 新增省略 --snapshot 时自动生成快照 ID (#1064)
- 新增 SLS 运维日志输出用于仪表盘指标 (#1059)
- 新增 diff 的可选 -t 参数，用于将快照与当前工作区对比 (#848)
- 新增按祖先数量 rollback 和快照 DAG 追踪 (#877)
- 新增基于 cron 的定时 checkpoint 快照 (#819)

### Fixed

- 修复 --snapshot/-s 作为主参数的处理及插件参数对齐 (#1103, #1064)
- 修复 SKILL.md 与实际 CLI/插件实现的同步 (#847)
- 修复 init 和 recover 对被替换的 workspace 符号链接的防护 (#860)
- 修复 init rsync 去除 --copy-unsafe-links (#873)

## 0.3.3

### Added

- 新增每工作区策略覆盖，支持 hermes/openclaw 插件 (#721)
- 新增 `/proc` cwd 占用者检测，用于 init 和 rollback (#684)
- 新增 Hermes 适配器运行脚本 (#617)

### Fixed

- 修复 rollback 中的写锁竞争和 cwd 检测死锁 (#721, #684)
- 修复非 UTF-8 路径和路径穿越快照 ID 的输入验证 (#695, #678)
- 修复 seccomp 架构选择、工作区注册并发和 RPM 打包问题 (#695, #684)

## 0.3.2

- 修复 openclaw 卸载时未从配置中移除工具白名单
- 修复父路径拒绝规则作为工作区级别规则应用于 skill 和 openclaw 插件

## 0.3.1

- 修复插件工作区配置注册和自动加载
- 拒绝将 hermes cwd 本身或其父路径作为工作区路径
- 修复插件工具优先使用显式 workspace 参数而非配置
- 修复 skill 删除需要 --force 参数
- 修复 daemon 工作区路径验证和 fswatch 文件描述符泄漏
- 移除未使用的 btrfs_ops.rs 模块

## 0.3.0

- 新增 openclaw 插件脚手架
- 新增 hermes 插件脚手架
- 将 ws-ckpt skill 改为 agent 无关，在调用时提示输入工作区
- 遵循 `make install` 契约用于 build-all 集成
- 修复 list 和 diff 子命令的缺陷
- 将 daemon 改为有状态

## 0.2.0

- 新增 auto_cleanup 功能及开关
- 统一通过 TOML 文件修改配置
- 新增全局 CLI 警告：当任意工作区快照数 >1000 或文件系统使用率 >90%
- 修复后端检测和 daemon 状态恢复逻辑
- 修复 daemon 重启后镜像大小配置不生效
- 移除过时的 fs_warn_threshold_percent 参数
- 修复 config.toml 作为示例文件分发

## 0.1.0

- 带 Unix Socket IPC 和 Bincode 二进制协议的 Daemon
- `init` / `checkpoint` / `rollback` / `delete` / `list` / `diff` / `cleanup` / `status` / `config` 命令
- 后台调度器：自动清理、健康检查、孤立恢复
- 多后端：btrfs-base / btrfs-loop / overlayfs 自动检测
- TOML 配置持久化及运行时热重载
- systemd 服务及 Alinux 4 RPM 打包
