# 更新记录

[English](CHANGELOG.md)

正式发布 Omarchy 版本时，在这里记录用户可见的变化。

## [Unreleased]

## [0.1.3] - Unreleased

ANOLISA Omarchy 集成的首个正式版本。

### 新增

- 新增 cosh 和 Qoder 的原生顶栏面板，用户可打开工作终端、查看本机 sec-core 扫描记录和 Tokenless 工具输出估算。面板默认使用英文，可在设置中切换为简体中文（[#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)）。
- 分别提供 cosh 和 Qoder 的账户配置入口，用户可在 cosh 中配置模型，并选择在 Qoder CLI 中配置账户或由插件保存 PAT。配置可以跳过，之后从设置重新进入。Qoder 从官方服务单独下载，推荐版本为 1.1.84（[#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)）。
- 提供带校验和进度提示的 Linux x86_64 预编译安装器，用户机器无需编译。`help`、`status` 和 `doctor` 命令介绍组件用途，并显示安装、配置和服务状态（[#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)）。

### 修复

- 防止 mise 的缺失命令处理覆盖 cosh 的 AI 路由，让 cosh 识别出的自然语言请求可以到达已配置的模型（[#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)）。
- 修复从首页或设置进入 Help 时弹窗立即收起的问题，用户可在中英文界面中停留阅读并滚动查看帮助（[#10513](https://github.com/agentic-os-org/ANOLISA/pull/10513)）。
- 随包提供 Tokenless 0.9.8，并在生成安装包前检查它与包内 Provider 的兼容性，修复 Qoder 增强请求因 CLI 拒绝 Provider 字段而失败的问题（[#11005](https://github.com/agentic-os-org/ANOLISA/pull/11005)）。

### 包内组件版本

| 组件 | 版本 |
| --- | --- |
| AW | 0.2.2 |
| sec-core Provider | 0.2.2 |
| Tokenless Provider | 0.2.2 |
| cosh-ng | 0.30.0 |
| sec-core | 1.2.1 |
| Tokenless | 0.9.8 |

Qoder CLI 单独下载，不包含在安装包中。
