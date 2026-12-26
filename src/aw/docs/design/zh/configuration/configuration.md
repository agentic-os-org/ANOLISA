# 统一配置边界

[English](../../en/configuration/configuration.md)

[设计索引](../README.md) · [架构总览](../architecture.md)

`aw-config` 负责期望配置解析；`aw-contracts` 继续负责能力 wire Schema、canonical
编码和记录约束。用户配置不修改已有 Schema，也不能让现有 Registry 将任意
Provider JSON 当作 canonical wire 元数据接受。

`AWConfiguration` 外层将版本、对象种类和身份与 `spec` 分开，运行状态不作为
期望输入接受。这借鉴声明式对象结构，不引入 Kubernetes API 或依赖。Provider
实例是命名对象，由有序事件步骤引用，同一个实现可以实例化多份私有配置。

不可变的配置 Schema 在进程内共享编译结果。每份文档仍分别执行解析、结构和跨字段
校验，配置及准入结果不缓存；独立服务进程继续验证自己的输入。

Schema 是字段结构的权威定义。可复用离线校验器将有界 YAML 或 JSON 解析成 JSON
数据模型，校验结构后检查静态关系。JSON 作为 YAML 1.2 子集走同一条有界路径。
`Configuration::as_value` 暴露已校验文档，不另外维护公开
Rust 字段模型，也不隐式填入默认值。Provider 私有对象保留有限小数和 Unicode
键，已有 wire 编码保持不变。Host 与服务根据完整原始配置字节计算版本，因此
格式变化也会选择不同的 revision。

## 短策略与部署绑定

`aw/v1alpha2` 只包含能力意图。`aw-deployment/v1alpha1` 绑定事件为空的既有
`AWConfiguration`、版本化能力 Provider 和可选的应用 Shell 映射。
`ShortPolicy::expand` 将绑定与 `aw_adapter::policies()` 组合，并通过既有
`Validator` 校验确定性的 v1alpha1 JSON。

原文、映射和有效配置摘要分别独立。旧格式 Host 与 Service revision 保留精确原始
字节；短策略运行快照使用展开后的 JSON 字节。展开位于 CLI 配置与实例准备边界，
回调不读取 YAML，也不重建 Provider 映射。自定义 Provider、原生／布尔 Hook
继续使用 v1alpha1，不根据能力名称推断其语义。

## Provider 与原生步骤形态

Provider 省略 `protocol` 时选择仅执行 invoke 的 `aw-hook/v1alpha1`。步骤省略
`operation` 或填 `invoke`，声明命中后的 `effects`，可选填写 `reason_code`。
命令接收标准化事件，默认返回一个 JSON 布尔值。Hook 的 `config` 省略或填空对象。
短策略只在命令项显式设置 `reply: decision` 时将该字段写入 Provider，并按[命令 Hook 回复](../../../../../../docs/developer-guide/zh/aw/configuration.md#命令-hook-回复)设置输出上限。
Host 在本地将效果与 Adapter 能力对照，不执行发现或私有配置校验方法。true
投影步骤的全部 effects，false 不请求效果；执行或解码错误保留步骤的失败处置。

结构化 Provider 使用 `protocol: aw-provider/v1alpha2`，步骤声明 `operation`
和 `effects`。准备阶段执行 `describe` 与 `validate_config`，再将请求效果与可信
Adapter 能力对照。当前运行时准入输入提交 `observe`/`block`、工具前
`observe`/`block`/`replace_input`、工具后 `observe`/`replace_result`，以及
DeepSeek Harness 最终结果的 `observe`/`block`。

现有原生 Hook 命令使用 `protocol: native-hook/v1alpha1`、空 `config` 对象，
步骤填写 `native: {}`，不填 `operation`、`effects`，混用两种形态会被拒绝。
原生命令不执行结构化握手；Host 保留字节输出与原生退出状态供 Adapter 转交，
并提供与结构化步骤一致的有界执行和审计元数据。原生输出不声明跨框架 AW 效果。

`spec.agents.<id>.qoder.sequential` 是 Qoder 专属可选设置，应用到生成的原生
Hook 组，属于 Adapter 配置，不属于 Provider 或共享执行策略。全部匹配原生组
如何调度仍由 Qoder 决定；其他组要求 sequential 时，false 不会强制并行。

静态校验拒绝未知公共字段、重复键及步骤 ID、悬空 Provider/guard 引用、非法工具
选择器、不匹配的事件效果、失败动作或步骤协议。目标具备审批回调时，
`tool.before` 与 `permission.request` 的启用步骤可以声明 `ask`。两类事件的
`approval_timeout_ms` 取值为 100 至 300000 毫秒，默认 60000 毫秒。Provider 的
`budget_ms` 独立计时。DeepSeek Harness 在已验证的 Agent loop 提交边界接入独立的
`security.violation` 最终结果步骤。运行时仍拒绝 `tool.before.guard`，
也不保证全局 Hook 顺序。

控制效果及失败处置不能通过 `required: false` 丢弃。运行时准入和原生采用分开
验收。Qoder 启动器接通受支持的工具回调；QwenPaw、OpenClaw、Hermes Adapter、
sec-core 集成及安装包仍待后续交付。cosh、桌面客户端和 Herdr 可以独立使用公共
服务接口，配置字段和库依赖都不要求它们存在。

运行边界与回调关联见[完整字段参考](../../../../../../docs/developer-guide/zh/aw/configuration.md)
和[本地服务合同](../runtime/local-service.md)。顺序输入重写链和跨框架审批尚不属于当前
原生 Adapter 合同。
