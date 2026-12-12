# AW 架构边界

[English](../en/architecture-boundaries.md)

AW 内部接入库随 AW 编译，具体 Provider 通过进程协议接入。AW 负责运行接入与
Provider 配置；组件 owner 构建自己的后端，distribution 选择并封装这些交付件。

## 生命周期归属

启动 Agent 的一方拥有其生命周期。`aw run` 可按启动合同管理自己创建的子进程。
SDK、插件和 `--sdk-pid` 侧边挂载只管理自身注册、回调和资源。
`tool.before` 阻断只授权拒绝本次派发，`tool.after` 脱敏只授权处理本次结果。
两者均不授予终止 Run、关闭会话或封锁 worker 的权限。

原生 `aw run` 路径先完成所选 Provider 的发现、配置校验和步骤准入。启动器取得
活跃子进程后，由 Service 核验并绑定到受管实例，再放行子进程执行 Agent。启动器
负责终端交接、信号传递和进程组清理。原生 Hook 的就绪状态和必需效果仍分别在
框架启动及实际执行点核验。

`--sdk-pid` 由应用进程启动协作监听。CLI 通过管理端点请求挂载，SDK 在语义端点
核验 PID 与启动时间，确认已安装的路由，再在实例下建立任务 Scope。启动、调度和
退出由应用控制。两种模式共用 Host、Provider 执行和审计链。

参见[服务端点](runtime/local-service.md#端点)及
[Provider 身份合同](../../../../../docs/developer-guide/zh/aw/providers/protocol.md#身份)。

所有侧边挂载必须遵守五条约束。

1. **保障原生服务启动。** 配置或安装失败应通知挂载方。只有回调确实可用才能报告 Ready。
2. **将故障限制在对应操作。** 观察失败可跳过，必需检查无法完成时在执行前拒绝本次操作。
   已执行工具的受保护结果无法核验时，隐藏原文并向模型返回安全提示，让当前 Run 继续。禁止自动重放工具。
3. **保障后续请求独立准入。** 隔离异常的 AW 绑定。仍在运行的任务和凭据由原所有者持有，
   直到确认收尾。AW 释放失败不得导致 worker 停止服务。
4. **保留原生取消、异常、回复和退出语义。** 清理诊断不得覆盖原生执行结果。
5. **按宿主能力恢复挂载。** 限制发现和清理的等待时间，避免每个请求重复等待。
   支持重新挂载的 SDK worker 复用后台连接机制，在下一次安全的任务边界采用新注册，无需重启。
   独立的 [Hermes Gateway 插件](adapters/hermes-adapter.md) 缺少重新挂载接口。
   注册回执丢失时，先隔离归属未确认的绑定，核对注册和子进程归属，再重启对应 Gateway 完成挂载。

适配器负责映射原生工具名和交付决策。事件与步骤的选择器同时命中才触发对应检查，
带框架限定的选择器按原生名称匹配。影子观察也可以触发事件。事件一旦开始，适配器须保留完整
回调顺序，由 Service 执行策略并完成收尾。只有命中的强制检查可以限制派发或结果交付。
仅为后置 Hook 记录调用时，框架仍可在执行前整理参数。

当前任务依据已准入的策略快照识别无关工具。策略可能更新，上一任务的选择器不能授权新任务交付原文。
已配置保护且当前策略未知时，局部拒绝无法核验的操作。没有输入检查时，文本回复可继续。
显式输入检查仍可拒绝本次提交。

适配器须核查流式事件、持久化结果和错误通道。框架无法隐藏原文或表达局部拒绝时，应在安装或派发前
拒绝不支持的保护组合，并在适配合同中说明实际限制。显式允许无保护降级时，须说明原文可能直接交付。

验收需覆盖挂载前、执行中及释放时失联，核对工具副作用、流式事件、模型上下文、同轮下一工具、
独立请求和原生取消。支持重新挂载的 SDK worker 需验证进程内恢复，独立 Gateway 需验证
隔离、归属核对和重启恢复。测试使用合成数据，故障日志只记录阶段和错误类别。

## 目录与责任

```text
ANOLISA/
├── src/aw/                         # 10 个框架 crate 的 virtual workspace
│   ├── Cargo.toml / Cargo.lock
│   ├── crates/
│   │   ├── aw-adapter/
│   │   │   ├── src/                # 方言、能力目录、原生校验与回复转换
│   │   │   └── native/             # Python / JavaScript 桥接资产
│   │   ├── aw-contracts/           # src/（含 source.rs、hook_plan.rs）、schemas/、tests/
│   │   ├── aw-config/              # 配置解析与静态校验
│   │   ├── aw-provider/            # 通用 Provider 协议与视图契约
│   │   ├── aw-exec/                # 有界进程执行
│   │   ├── aw-host/                # Provider 准备与调用
│   │   ├── aw-core/                # Hook 策略准入、Source 求解器、PreparedRoutes 路由编译、计划执行 API 与 Journal
│   │   ├── aw-cli/                 # 统一 aw 命令入口
│   │   ├── aw-service/             # 客户端、服务与运行状态
│   │   └── aw-package/             # AW 扩展管理与配置编辑
│   ├── tests/                     # 回归矩阵、原生验收清单与共享检查
│   └── scripts/                   # 统一检查入口
├── providers/                     # 具体 Provider 的独立协作目录
│   ├── ask/                       # Shell 审批
│   ├── agent-sec-core/            # 独立 workspace、锁文件、源码与测试
│   └── tokenless/                 # 独立 workspace、锁文件、源码与测试
├── src/agent-sec-core/            # 安全引擎及公开产品接口
├── src/tokenless/                 # 压缩引擎及公开产品接口
└── distribution/                  # OS 组合发行
    └── packaging/aw/              # 构建/打包脚本与具体 Provider 模板
```

`providers/` 接受第一方和社区实现，也允许 Provider 在外部仓库维护、使用其他语言。
收录的 Rust 实现使用 `aw-provider-ask`、`aw-provider-sec-core`、`aw-provider-tokenless` 包名和二进制名。
AW workspace 的普通依赖和测试依赖均不引用它们。

短策略解析与确定性展开归 `aw-config`，原生 Shell／结果声明归 `aw-adapter`，
`aw-cli` 将二者与生成的部署绑定组合。具体 Provider 版本、程序和 backend 位置
仍由发行或部署提供，框架 crate 不依赖具体 Provider 实现。

## Adapter 与服务之间传什么

`aw-cli` 提供统一 `aw` 命令；独立 `aw-package` 可执行文件已删除，Rust crate 保留。
CLI 通过 `aw-package` 完成本地 Provider 管理与离线编辑；文件校验与事务保留在其
私有 `store` 模块，运行时读锁归 `aw-exec`。产品安装仍归发行方或原生管理器负责。`make -C src/aw build` 构建 AW CLI，
`make -C distribution aw-packages VERSION=0.2.4 COMPONENTS='core sec-core tokenless' OUTPUT="$PWD/target/aw-packages"` 调用 `distribution/packaging/aw/`
中的普通构建/打包脚本；具体后端打包和配置默认值由 distribution 管理。
`aw-service` 以库形式提供客户端与服务；底层库不依赖 `aw-cli`。
启动器和服务共同使用 `aw-adapter`；Adapter 不依赖 service、Host 或 CLI 内部类型。

本地 AW 扩展安装使用 `aw install --prefix ... --bundle ...`，原生 Hook 注册使用
`aw connect --config ... --agent ...`。混用安装和原生注册选项会在写入前失败。新的本地包须声明 Provider 协议，
拒绝 `manifest.json` 与 core/后端 bundle。此入口不下载 URL、不调用原生包
管理器，也不激活 Provider。已安装的 Provider 也可直接通过 `transport.argv`
接入，无需 AW 包记录；RPM 所有的文件保留 RPM 管理权。

| 接口或状态 | 归属 |
| --- | --- |
| `NativeOptions`、`InstallOptions` | CLI 解析参数后交给 Adapter 的类型化选项 |
| `NativeContext` | 仅包含目标、实例 ID 与工作目录，用于原生事件转换 |
| `LaunchPlan`、`Readiness` | Adapter 返回注册计划；启动器执行并等待就绪 |
| `LaunchFiles`、取消标志 | 启动器提供文件访问与取消信号，保留目录和进程所有权 |
| `Client`、完整 `Binding`、wire 类型、`HookBinding` | 保留在服务与 CLI；Adapter 不持有连接或 RPC 状态 |
| 原生关联、完成阶段与回复 | Adapter 解释原生字段，返回比较数据或回复；CLI 输出并处理退出 |
| `RouteOptions`、`PreparedRoutes` | Adapter 方言向 `aw-core::routes::compile` 提供声明式 `RouteOptions`；服务在每个 `Instance` 与任务 `Scope` 上缓存不可变 `PreparedRoutes` 快照 |
| 实例、事件、claim、预算、取消、审计 | 服务持有并执行约束 |

Qoder 的步骤排序要求、Hermes 的观察/转换阶段、OpenClaw 的替换后观察，以及
观测来源的 framework 别名归 Adapter。`reload::resident_supported` 的标准常驻 Source
Profile 兜底校验要求 `aw_adapter::select` 已注册对应 Adapter，使未知 Adapter 在注册期即早失败
（`registration_adapter_unsupported`），待后续 Source SPI 接管回调归一化后再开放非 catalog 来源。
服务继续固定初始快照、检查关联摘要和
单次调用。原始 native bytes 使用服务传入的严格 JSON 解码器核对，不接受回调
自报的 `verified: true`。

运行路径仍为 `aw-service → aw-host → aw-exec → Provider`。结果由 Adapter 转成
原生回复，Agent 决定是否采用。服务复用 `aw-core::FileJournal`，不经过 Core 计划 API。
原生权限、安全拒绝、PreTool 新调用要求和 PostTool 授权文本槽规则保持不变。

## Schema 与演进

架构总览的[Schema 归属](architecture.md#schema-归属)统一定义合同归属、
受支持版本演进和迁移要求。活跃 Schema 清单以该章节引用的 Registry 和目录清单测试为准。

## 组件 owner 与 OS 发行方

`providers/` 是源码协作空间，构建和发布责任属于各组件。目标是让每个一方 Provider
只依赖固定版本的公共 AW 库，就能在 ANOLISA 仓库外构建、测试和发布；自身的第三方库
和后端依赖由 owner 管理。Provider 不应依赖 AW 服务内部类型、其他 Provider 的源码
或整个 OS 源码树。

| 角色 | 责任与交付物 |
| --- | --- |
| AW 维护方 | 发布公共 SDK、进程协议和兼容性测试，定义版本兼容边界 |
| Provider owner | 实现与契约测试、固定依赖、版本化产物、后端要求及安装说明 |
| OS 发行方 | 选择组件版本、核对来源与校验和、验证组合兼容性，完成安装与升级交付 |
| 第三方实现者 | 按公开进程协议交付程序，通过 YAML 接入；语言与源码仓库自定 |

OS 发行方消费组件产物，不接管各组件的内部实现。随产品交付的后端依赖纳入分发验证，
外部安装的 Provider 则按其公开契约接入。公共 SDK 是源码接口；运行时边界是
JSON/stdio 协议，不承诺 Rust 二进制 ABI 稳定。

### 独立交付

Provider 拥有独立 workspace、锁文件和测试入口。收录的实现仍通过仓库内路径
使用 AW SDK，Tokenless 组合测试引用 sec-core Provider。这些实现要在仓库外
构建，仍需已发布且固定版本的 SDK 包。

集成构建共同选择并验证框架、Provider 与后端版本。Provider bundle 声明自己的
ID 与版本；AW 扩展 API 要求进程协议，不要求匹配 AW core 包记录。
core 与后端安装不属于 AW 的 Provider 管理 API。

## 回归边界

从仓库根运行 `python3 src/aw/scripts/check.py`。入口分别检查框架与各个 Provider workspace 的
格式、Clippy、locked 测试和 rustdoc，再核对合并后的可运行用例、能力矩阵和
Python/JavaScript 摘要向量。缺失 Provider workspace、反向依赖、漏掉矩阵用例、
被忽略的必跑测试或越界源码都必须失败。

Adapter 单元测试随实现迁移；服务、CLI 和 Provider 的组合测试继续覆盖预算、取消、
安全与压缩。原生桥接资产不改变内容，仅更新引用路径。真实 SDK/CLI 与真实
Tokenless/RTK 的验收保留在独立集成流程，日常门禁通过不代表这些验收已经完成。

依赖表与代码入口见[架构总览](architecture.md)，
原生验收边界见[贡献指南](../../../CONTRIBUTING_zh.md)。
