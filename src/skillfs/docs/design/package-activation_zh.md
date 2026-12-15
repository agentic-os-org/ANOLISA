# 只读插件包内的 Skill 激活

[English](package-activation.md) · [Agent Plugins 1.0，P3](agent-plugins.md#4-skill-activation-and-provenance)

**本文供 SkillFS 和 sec-core 维护者评审。** 用户批准一个 Skill 后，从插件目录和投影目录都应读到同一版本。插件包保持只读。批准范围限于该 Skill 和它的配套文件。客户端单独管理 MCP 服务和扩展。

在 ANOLISA `ef1983d49` 上，[挂载选项](../../crates/skillfs-cli/src/mount_file.rs)禁止为插件包开启激活功能。[sec-core 账本](../../../agent-sec-core/v2/crates/asc-capability-skill-sec/src/ledger.rs)把版本保存在实际 Skill 目录内。[发布激活状态](../../../agent-sec-core/v2/crates/asc-capability-skill-sec/src/activation.rs)时会更新该目录中的文件和扩展属性。[控制写入](control-socket-resolver.md#relationship-to-activation-writes)和[命令回退](../security/external-decision-protocol.md#fallback)也使用该目录。双方实现包外状态管理并通过下文的验收后，才能开放 P3。原有非插件挂载继续使用现有协议。

## 每个 Skill 使用一个身份

插件索引与两个挂载视图已共用同一目录身份。S1 服务通过 `with_packages` 查询索引。
插件挂载的 CLI 仍禁用控制套接字。包外状态与刷新需要下文的 sec-core 集成。

以插件根目录 `/srv/reports` 和 Skill `summarize` 为例，`/plugins/reports/skills/summarize` 和 `/skills/summarize` 共用 `canonicalSkillDir = /srv/reports/skills/summarize`。解析实际路径前，保留经过词法规范化的插件根目录绝对路径。以其下的 `skills` 目录作为 `canonicalRoot`，以 `summarize` 作为 `skillId`。[Notify v2](notify-v2.md) 保持不变。不同插件根目录中的同名 Skill 各有独立记录。

挂载时，按规范路径为已接受的 Skill 建立索引。扩展 [S1](control-socket-resolver.md) 时，先精确查询插件索引，再应用原有单根目录规则。使用[插件加载器](../../crates/skillfs-core/src/plugin/containment.rs)解析指向包内的目录链接。把索引项绑定到已验证的实际目录及其设备号和 inode。向 sec-core 返回实际路径和目录身份，供扫描使用。每次访问都应用实际目标所属 Skill 的策略。遇到归属不明、目录身份变化或查询受管包内的未知路径时返回错误。仅对受管根目录以外的路径返回 `managed=false`。

## 发布与刷新

运维人员为每个安全域指定一个绝对路径作为状态根目录。该目录与所有源目录和挂载点相互独立。仅 sec-core 可以写入。SkillFS 需要读取权限。禁止业务进程直接访问。双方校验属主和权限，以可信目录描述符为起点打开下级目录，禁止跟随符号链接。启动时拒绝不可信的状态根目录。禁止状态目录和插件目录通过别名共享同一文件。

对 `canonicalSkillDir` 的 UTF-8 字节计算 SHA-256，以小写十六进制摘要命名状态根目录下的子目录 `S`。摘要用于定位目录。签名清单把快照绑定到完整的 Skill 身份。

1. sec-core 持有[该 Skill 的锁](../../../agent-sec-core/v2/crates/asc-capability-skill-sec/src/service.rs)时，核对源目录身份，验证签名清单和快照内容。先将完整的只读快照发布到 `S/.skill-meta/versions/<version>.snapshot`，再允许选择该版本。
2. 在文件激活模式下，sec-core 通过同一文件系统上的重命名操作原子替换 `S/.skill-meta/activation.json`。沿用[版本 1](../../crates/skillfs-fuse/src/security/activation.rs) 的记录格式。相对目标路径选择 `S` 下的快照。阻止访问或等待审批时，将目标设为空值以隐藏 Skill。忽略包内的激活元数据和扩展属性。
3. 发布后，sec-core 先释放该 Skill 的锁，再通过[已认证的控制套接字](control-socket-resolver.md#endpoint)按 `canonicalSkillDir` 请求刷新。拟新增的操作不携带目标路径。SkillFS 对插件项拒绝原有的 `meta.writeActivation` 和 `meta.setActivationXattr` 操作。
4. SkillFS 串行处理同一 Skill 的刷新请求。启动和刷新时，读取最新记录或查询决策程序。决策程序可以获取同一把锁。此次查询不得再次触发刷新。选择快照时，核对完整的相对路径，并持有 `S` 下目标目录的描述符。一次替换两个视图共用的映射，清除相关缓存后再确认结果。保留旧快照，直到使用它的读取方全部释放。

sec-core 未收到确认时，报告更新待确认，并按最新记录重试刷新。启动时重新核对状态。SkillFS 切换映射后，激活决定在挂载点生效。读取或验证状态失败时，将映射切换为 `Hidden` 并报告原因。新打开的文件不得回退到实际源文件。已打开的转换文件句柄保持原有内容。

回滚包内 Skill 时，选择 `S` 下已获批准的快照，重新执行发布和刷新步骤。包内源文件保持不变。

## 外部决策命令

文件模式和命令模式互斥。处理插件时，决策程序必须明确支持包外快照。拟为 `fallback` 使用 `targetKind = relative_to_state_dir`，目标沿用 `S` 下的快照相对路径。向决策程序传递规范身份和已核验的实际路径。返回的身份必须与请求一致。SkillFS 根据索引中的身份确定 `S`。拒绝绝对路径、目录穿越和当前 Skill 范围以外的目标。已有决策程序继续使用版本 1 协议。仅在决策程序明确返回 `current` 时，才可选择已核验的实际源目录。收到 `hidden`、无效响应或决策程序报错时，隐藏该 Skill。

## 评审与验收

开放 P3 前，双方需确认状态根目录配置和账号权限、刷新请求与确认格式，以及传递规范身份和新目标类型的决策协议版本。未支持的组合保持禁用。

使用 SquashFS 等只读文件系统存放插件包。在仅属主可访问的目录中使用经过认证的控制套接字。每次操作后核对两个视图。

| 验证操作 | 预期结果 |
| --- | --- |
| 刷新期间查询决策程序。 | 查询可以获取该 Skill 的锁。一次刷新请求只收到一次确认，查询不会触发下一次刷新。 |
| 批准、切换版本、回滚和撤销。在重命名前中断发布。丢失确认后重试。 | 两个视图选中同一份完整版本或同时隐藏 Skill。包内文件和扩展属性保持不变。 |
| 在单个 Skill 的状态缺失、不可读、格式错误或不可信时启动和刷新。检查快照缺失和命令回退目标无效的情况。 | 对该 Skill 的新查找和打开操作失败。其他 Skill 仍可用。 |
| 在两个包中使用同名 Skill。测试包内目录链接、从其他 Skill 或包级资源指向目标的别名。 | 各路径执行目标 Skill 的策略。同一 Skill 内的链接可用。目录列表、发现信息和收件箱路径均不暴露隐藏内容。 |
| 分别写入隐藏的 Skill、保留的 `.skill-meta` 和可见的只读文件。 | 依次返回 `ENOENT`、带审计记录的 `EACCES` 和 `EROFS`。 |
