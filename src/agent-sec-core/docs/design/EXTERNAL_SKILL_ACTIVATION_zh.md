# Skill 外置激活

[English](EXTERNAL_SKILL_ACTIVATION.md)

本地 #13000 实现遵循[插件激活提案](../../../skillfs/docs/design/package-activation.md)中
sec-core 的分工，将精确只读包来源接入实际 Rust CLI → daemon UDS RPC → SkillSec
executor → 签名账本路径。它不启用 SkillFS 插件挂载激活；外置消费、刷新和 provider 协商
仍由 #13001 联合完成。

## 可信部署

root-owned SkillSec 配置可显式增加 `externalActivation: {stateRoot, skillDirs}`。
运维预先创建位于全部来源与挂载树之外、服务账户拥有且 group/other 不可写的绝对状态根。
`skillDirs` 为 1–1024 个精确、相互独立的物理目录，进入有效 managed discovery scope，
daemon 启动时固定 dev/inode。缺失来源保留不可用绑定，重启前不自动接纳后来出现的目录，
其他 Skill 仍可用；不安全状态根仍拒绝启动，重复物理目录别名也被拒绝。与配置的 SkillFS canonical/live roots 重叠的绑定拒绝启动，
避免直接来源无声退回 FUSE I/O。原有配置所有权校验、请求授权、直接来源的所有权隔离和
锁后复核保留；RPC 不能自报外置路径或绑定。部署须拒绝 workload 直接访问状态，仅向
SkillFS 授予读取权限。

能力的 `with_external_activation` 准备直接来源绑定，`with_external_state` 也支持供将来
认证集成使用的可信 inode-pinned resolver 映射；`bind_external` 在 executor 准备阶段注入
配置。未登记来源继续使用来源内状态和 xattr，配置来源目录替换时拒绝而非自动重新绑定。

## 存储与生命周期

规范身份 UTF-8 字节的 SHA-256 小写摘要选择每个 Skill 的状态子目录；签名 manifest 绑定
完整身份，快照为独立副本。忽略并保留来源激活元数据与 xattr，拒绝不安全状态、共享文件
硬链接和无效快照。复用已有快照暂存、hash/signature 校验、fsync 和原子 rename，完整快照
先于 schema-1 activation.json 发布，等待审查以 null target 表示。

现有 scan/certify/decide/show/activate/export/audit/check 使用外置账本。外置回滚要求
显式已批准版本，并发布新签名副本，不向来源恢复文件。外置 block 保留到后续扫描，直至显式 allow/clear。Show 增加
`externalActivation: {stateDirectory, refreshPending, decision}` 供已授权调用者检查。启动发现重建配置绑定，
使用既有 worker 的 scan/activate 路径，不引入独立调度器或私有登记表。

## 刷新与 provider 边界

激活发布后，executor 通过 `SkillEnvironment::reload_external` 集成端口调用
`refresh_external`，回调位于 Skill 锁之外。provider 查询可获取同一锁，不发布也不递归刷新。
持久随机发布代次保护重试确认，包括 ABA 更新；只有确认到达且发布未变化才清除 pending。
并发请求重新取得锁后按磁盘标记返回状态；同一代次已被另一请求确认时，迟到的未确认
回复不会再报告 pending。写入在所属 daemon 内串行化；同一状态根须由单个 daemon
写入，不支持多个独立服务并发写入。

当前 SkillFS 控制契约没有外置 reload 操作。默认端口明确返回 Unsupported，保留
`refreshPending`/`activationPending` 和 `refreshError`；activate 与启动发布可重试，
不发送猜测性控制方法，也不伪造确认。进程内消费者夹具验证该端口的丢失确认、重试和
可重入查询；这不等于已认证 SkillFS 传输或已安装 FUSE 映射。

实际 CLI `skillsec resolve <dir> --json` 复用 Show RPC，只读输出一个 schema-1 provider
对象。普通可信快照选择 `relative_to_skill_dir`；外置来源返回 hidden 及 null target/targetKind。
现有 v1 消费者不接受 `relative_to_state_dir`，因此能力选择仅供 sec-core 检查，不冒充已协商
wire version。`scan <dir> --json` 也支持现有可选预扫描步骤。

## 验收与未完成集成

`tests/v2/external_activation_entry.py` 使用隔离配置/状态、真实 Linux 只读 bind mount，
启动实际 root daemon 和 CLI 二进制；可对未修改基线和修改后二进制执行同一请求。它检查
批准、版本切换、回滚、撤销、同名隔离、pending 重试、v1 provider 隐藏、普通来源兼容，
以及包 hash/mode/mtime/ctime/xattr 不变。会话间显式更新一次合成包，建立两个历史版本；
后续激活操作必须保持固定的新包不变。测试不直接调用能力服务。
测试还在 daemon 会话间注入中断磁盘状态：已签名撤销与旧 latest/activation 记录并存时，
真实 scan 入口修复发布前仍保持隐藏。这是磁盘分裂状态模拟，不是真实断电或存储故障。
单元测试验证重启协调、临时文件清理、并行决策和重叠刷新确认。

针对性用例还覆盖不安全状态、身份/快照篡改、硬链接、来源替换、所有权隔离、锁释放、
丢失确认、并发和 ABA 发布。开启 SkillFS 前仍须约定其 state root 配置及 reader 账户、
认证 reload 请求/确认、外置 provider 版本和身份参数。规范 S1/package mapping、FUSE
双视图、缓存失效、链接/资源及旧句柄仍须 #13001 联合验收；本地测试不表示已发布支持或
完整端到端强制执行。

## 隔离的本地协议提案

本开发构建可在外置 SkillFS 契约未约定时验证 sec-core 的实际发送端和提供端。
这只是显式启用的本地协议提案，不是 SkillFS 兼容协议或受支持的插件挂载配置。

root-owned daemon 配置可设置绝对路径 `externalRefreshProposalSocket`，指向独立的服务
账户私有 Unix socket（目录 0700、socket 0600）。发送端校验内核 peer UID 与自身一致，
调用最长一秒、回复上限 16 KiB。请求是一行 JSON，包含
`protocol = sec-core.external-activation.proposal.v1`、新生成的 32 字节数组 `requestId`
和 `canonicalSkillDir`，不发送目标路径。回复须原样绑定这三个值，且
`packageViewInstalled = true` 与 `projectionViewInstalled = true` 才计为确认；
原有代次校验继续拒绝旧发布的确认。端点缺失、无效回复或确认不完整保留持久 pending，
`skillsec activate` 和启动发布通过同一生产路径重试；没有新增周期重试调度器。

`skillsec resolve <canonical-dir> --json --external-protocol-proposal` 复用实际 Show RPC，
返回该提案命名空间、完整规范身份、`decision`、`target`、`targetKind` 和 `refreshPending`。
只有已验证的外置快照及精确 `.skill-meta/versions/vNNNNNN.snapshot` 目标可返回
`fallback`/`relative_to_state_dir`，无效选择返回 hidden/null，不返回 `current`。
省略该参数时仍使用 v1 并隐藏外置快照。每个 Skill 的状态目录仍从运维预设状态根和
规范身份导出；提案不协商状态根或创建新的 resolver 映射。

`tests/v2/external_activation_proposal.py` 使用真实 CLI/daemon 和只读挂载，消费端为
本地 Unix peer 测试替身。它验证发布后发送、失败和错配回复、重试、确认、撤销重启、
旧版隐藏和来源/xattr 不变。该 peer 仅声称已安装，没有运行 SkillFS，也不能证明双视图
已更新。reader 权限、约定的认证传输/线版本、verified-live-path 参数及真实双视图执行
仍待联合验收；普通部署应省略提案配置及 CLI 参数。

外置刷新回调也在释放 executor admission 许可后执行，使另一 worker 存在时可重入的 provider RPC 仍能取得许可。每个 Skill 的锁和代次检查继续保护发布，普通来源的 admission 规则不变。
