# anolisa

[English](README.md)

ANOLISA 统一 CLI 网关——管理组件生命周期、框架适配器与遥测配置。anolisa 是 [ANOLISA](../../README_zh.md) 项目的主用户入口，通过一条命令完成所有组件的安装、更新、诊断和编排。

## 快速开始

```bash
# 列出可用组件
anolisa list

# 安装组件
anolisa install agent-memory

# 检查组件健康
anolisa status agent-memory

# 更新所有
anolisa update all
```

## 命令概览

### 一级命令 — 组件生命周期

| 命令 | 说明 |
|------|------|
| `list` | 列出可用组件（别名：`ls`） |
| `install` | 从配置的后端安装组件（raw / rpm） |
| `uninstall` | 卸载组件 |
| `update` | 更新组件、CLI 自身（`self`）或全部（`all`） |
| `upgrade` | 应用 RPM/system image 升级计划（system scope） |
| `status` | 显示组件健康状态 |
| `doctor` | 诊断问题并给出修复建议 |
| `logs` | 查询组件日志（`--severity`，别名 `--level`） |
| `restart` | 重启组件服务（`--dry-run` 仅列出 unit，不执行重启） |
| `repair` | 手工修改 RPM 后协调 ANOLISA 状态与 rpmdb |
| `adopt` | 将已有 system RPM 记录为已采纳安装 |
| `forget` | 仅删除状态记录，不执行包操作 |

`status` 和 `doctor` 允许修改 raw 安装中 `type = "config"` 文件的内容，
同时继续检查文件是否存在、权限和路径安全。

`logs --since <RFC3339>` 按包含边界的时间戳筛选，正确比较时区偏移和小数秒。
只有设置 `--since` 时，无法解析时间戳的记录才会被排除。

### 二级命令 — 管理

| 命令 | 说明 |
|------|------|
| `adapter` | 管理组件到框架的适配器 |
| `register` | 加入/离开 Agentic OS Co-Build Program |
| `env` | 显示环境检测结果 |
| `bug` | 生成 bug 报告（`--component cosh-ng` 时附加 cosh-shell 诊断包摘要；`COSH_SHELL_BIN` 可覆盖二进制路径） |
| `telemetry` | 管理遥测采集与上报 |

默认情况下，`anolisa adapter enable <component> openclaw` 会在宿主的各条命令
支持 capability consent 时同意插件声明的能力。添加 `--no-accept-capabilities`
可在安装和激活两个阶段拒绝自动授予同意。此选项不撤销宿主已有的授权，也不授予
unsafe-install 覆盖权限。

通过 `anolisa adapter enable tokenless opencode` 启用 Tokenless 本地插件。
ANOLISA 管理插件链接；启用或禁用后需重启 OpenCode。
自定义配置目录及已有安装的接管规则见
[adapter 参考](../../docs/user-guide/zh/getting-started/anolisa-cli.md#adapter)。

千问办公 QwenWorkCN 的原生 Bash 和 macOS 工作区 Shell 会话使用
`anolisa adapter enable tokenless qwenwork` 接入 Tokenless。完成后重启应用并在应用内
检查激活状态；CLI 验证文件，但激活状态为 `unknown`。已有脚本安装需先卸载再通过 CLI 启用。

Cosh adapter 通过 cosh 原生 registry 选择并启用交付的用户来源。需使用支持按身份清理
adapter 来源选择的 cosh-ng；enable 或 disable 后重启已有 cosh 会话。status 验证
catalog 配置，已有会话的加载情况报告为 `unknown`。

## 安装模式

| 模式 | 前缀 | 使用场景 |
|------|------|----------|
| `system` | `/usr/local`（或自定义 `--prefix`） | root 运行时的默认值 |
| `user` | `~/.local` | 普通用户运行时的默认值 |

可通过 `--install-mode user|system` 显式选择。

只读发现范围比修改范围更广：普通用户可以列出、检查和诊断可见的
system 安装，也可以让 adapter 识别它；生命周期修改仍然只作用于所选
scope。因此，即使 system scope 已安装同名组件，
`anolisa --install-mode user install <component>` 仍可创建独立的 user 安装。

## 全局选项

| 参数 | 作用 |
|------|------|
| `--dry-run` | 输出计划但不执行 |
| `--json` | 输出机器可读的 JSON |
| `-v, --verbose` | 增加详细程度 |
| `-q, --quiet` | 隐藏非错误输出 |
| `--no-color` | 禁用彩色输出 |

完整的命令形式、scope 行为与恢复流程见
[CLI 用户指南](../../docs/user-guide/zh/getting-started/anolisa-cli.md)。

RPM 安装支持 Yum 3 和 DNF 4。使用 `sudo` 执行 RPM `--dry-run`，
可在安装前检查依赖和冲突。

raw 安装可使用 `anolisa install <component> --backend raw --no-deps`
跳过运行依赖检查和安装，也支持与 `--all` 组合。使用组件前需自行确保
所需依赖可用。安装成功后会向 stderr 输出提醒，`--quiet` 可隐藏提醒。
RPM 后端不支持此选项，会明确报错。

## 架构

五 crate Cargo workspace：

| Crate | 职责 |
|-------|------|
| `anolisa-cli` | 命令解析、分发、终端 UI |
| `anolisa-core` | 组件解析、生命周期规划、适配器管理 |
| `anolisa-env` | 环境检测（发行版、架构、能力） |
| `anolisa-build` | 构建时代码生成与资源嵌入 |
| `anolisa-platform` | 文件系统布局、原生包查询与事务、systemd、权限辅助 |

支持双后端：**raw**（OSS tar.gz）和 **RPM**（yum/dnf 事务）。生命周期
planner 区分 ANOLISA 自有文件与 native package authority，并在副作用前
记录崩溃恢复意图。组件元数据通过 `component.toml` 声明。

ANOLISA 在 `share/anolisa/components/` 中交付 RPM 集成合同。组件 RPM 独立
交付运行时、plugins 和 skills，无须安装 ANOLISA 元数据。RPM install/adopt
将发行合同保存为状态快照，供适配器管理使用；raw 产物保留各自发布版本的合同。
`bash scripts/package-manifests.sh /absolute/manifests.tar.gz` 可生成
`scripts/install-anolisa.sh` 使用的数据包。
预构建归档和 native npm 包在 `bin/anolisa` 旁交付同一套 registry；请一起
保留 `bin/` 和 `share/` 目录。包含 `bin/anolisa-telemetry` 的构建会同时交付
与 CLI 同目录的常驻 worker；它只链接遥测核心，以减少常驻代码页。
未包含该程序的安装仍使用 CLI 的上报循环。升级时，RPM 安装/升级
scriptlet 与 `anolisa update self` 会重新执行 `telemetry enable`，重写 unit
并只重启本安装拥有的服务——即 `ExecStart` 指向本安装的 CLI 或 worker 的
服务；已选择退出采集的主机不会被重启。不再交付 worker 的升级会退休
旧二进制，并将 unit 重新指向 CLI 回退路径：运行中的服务经重写后的
unit 重启，未运行的服务只重写 unit 并 reload 管理器——不会被启动，
enablement 状态也保持不变，
因此下次启动不会指向已删除的二进制，被主动禁用的服务也不会被重新启用。离线的 `telemetry prepare --no-service`
路径只写入并启用 unit，供目标系统首次启动拉起，不会在构建环境中
reload 或启动任何服务。用户可感知的命令见
[telemetry 命令参考](../../docs/user-guide/zh/getting-started/anolisa-cli.md#telemetry)。手工只复制一个二进制文件时，需要另用安装器
部署数据包，才能管理 RPM 适配器。若 registry 合同仍由旧组件 RPM 所有，
安装器会拒绝覆盖；请先升级这些组件包。

raw backend 每次解析都会重新拉取 distribution index，仓库不可达时命令直接
失败。`repo.toml` 中旧的 `cache_ttl_secs` 和 `offline_fallback` 字段仍可正常
解析以保持向后兼容，但当前 raw backend 不会使用这些值。

## 环境要求

- Linux（x86_64 / aarch64）或 macOS 11+（arm64 / x86_64，功能受限）

Intel macOS 的预构建包和 npm 支持需要使用包含 `darwin-x64` 平台包的新版本。
官网安装脚本已同时支持 ARM Mac 与 macOS 11 及更高版本的 Intel Mac。
- 从源码构建需要 Rust ≥ 1.93

## 许可证

Apache License 2.0 — 详见 [LICENSE](../../LICENSE)。
