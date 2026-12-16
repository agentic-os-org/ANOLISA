# 安装

[English](../../en/aw/installation.md)

在 Linux 上安装 AW，以按需启用的 Provider 策略启动已有 Agent。
`anolisa install aw` 和公开 AW RPM 渠道尚未提供。Agent 应用、模型凭据和 Provider 后端（`agent-sec-core`、`tokenless`）需单独安装。

使用 Qoder CLI 时，需要已登录且支持原生命令 Hook 的版本（已验证基线：`1.1.64`）。其他 Agent 见[配置与启动](configuration.md)。

## 获取安装包

按目标平台选择归档来源：

| 来源 | 目标平台 | 获取位置 |
| --- | --- | --- |
| GitHub Releases（`aw/vX.Y.Z`） | Linux `x86_64`，`glibc >= 2.39`（如 Ubuntu 24.04） | [GitHub Releases](https://github.com/agentic-os-org/ANOLISA/releases?q=aw%2Fv)（核心与 Provider 归档、`SHA256SUMS`、配套 Python/npm SDK 及源码收据） |
| CI Integration 构建 | Linux `x86_64`，`glibc >= 2.39` | 目标提交的[已成功 AW Integration run](https://github.com/agentic-os-org/ANOLISA/actions/workflows/aw-integration.yml) |
| 源码构建 | Linux `aarch64` 或其他 glibc 版本 | [源码构建指南](../../../../contribute/zh/aw/building.md) |

解压前务必使用 `SHA256SUMS` 校验归档完整性。校验和仅用于检测文件损坏，并非发布者签名。

| 归档 | 包含内容 |
| --- | --- |
| `aw-core` | AW 命令行工具（`aw`） |
| `aw-provider-sec-core` | 安全检查 Provider 桥接程序（不含后端二进制） |
| `aw-provider-tokenless` | 工具输出压缩与命令改写 Provider 桥接程序（不含后端二进制） |
| `aw-provider-ws-ckpt` | 提交输入时创建工作区快照，随包提供 ws-ckpt Skill 和 Qoder 模板 |

Tokenless CLI 与 `agent-sec-core` CLI/daemon 请从各自组件发布件或 OS 软件包单独安装。使用 ws-ckpt 时，选择 `SHA256SUMS` 中列有 `aw-provider-ws-ckpt` 的发布版本或候选产物，并单独安装后端。

## 安装

### 1. 安装 AW core

在存放下载归档和 `SHA256SUMS` 的目录中执行以下步骤。

1. 校验归档摘要、解压 `aw-core`、安装到 `$HOME/.local`，并确认安装版本：

```bash
export AW_VERSION=0.3.0
export AW_BUNDLE_KIND=aw-core
export AW_BUNDLE="$AW_BUNDLE_KIND-$AW_VERSION-linux-$(uname -m)"
export AW_BUNDLE_DIR="$PWD/$AW_BUNDLE"
export AW_PREFIX="$HOME/.local"
export PATH="$AW_PREFIX/bin:$PATH"

verify_aw_archive() {
  awk -v archive="$1" '$0 == $1 "  " archive' SHA256SUMS | sha256sum --strict --check -
}

(
  set -e
  verify_aw_archive "$AW_BUNDLE.tar.gz"
  tar -xzf "$AW_BUNDLE.tar.gz"
  make -C "$AW_BUNDLE_DIR" install PREFIX="$AW_PREFIX"
  aw --version
)
```

2. 确认 `sha256sum` 对归档输出 `OK`，且 `aw --version` 打印已安装版本号。

如需安装到其他用户目录，修改 `AW_PREFIX` 即可。系统级安装可由管理员执行 `sudo make -C "$AW_BUNDLE_DIR" install PREFIX=/usr/local`。

### 2. 安装可选本地 Provider 扩展

将本地 Provider 归档安装到独立的扩展前缀（`$AW_EXTENSION_PREFIX`）。

> [!IMPORTANT]
> 下方命令默认使用 `user` scope。管理员以 root 写入系统级扩展时，必须同时使用 `sudo` 和显式 `--scope system`；仅使用 `sudo` 不会切换 scope。同一扩展前缀须保持统一的 scope。

1. 校验、解压并安装 Tokenless Provider 归档（需要安全检查时，对 `aw-provider-sec-core` 执行相同步骤）：

```bash
export AW_PROVIDER_BUNDLE="aw-provider-tokenless-$AW_VERSION-linux-$(uname -m)"
export AW_EXTENSION_PREFIX="$HOME/.local/lib/aw/extensions"
(
  set -e
  verify_aw_archive "$AW_PROVIDER_BUNDLE.tar.gz"
  tar -xzf "$AW_PROVIDER_BUNDLE.tar.gz"
  install -d -m 700 "$HOME/.local/lib/aw"
  aw install --prefix "$AW_EXTENSION_PREFIX" --bundle "$PWD/$AW_PROVIDER_BUNDLE"
  aw list --installed --prefix "$AW_EXTENSION_PREFIX"
)
```

2. 确认 `aw list --installed` 显示已安装的 Provider 包 ID 与版本号。

若 Provider 二进制已由 RPM 或其他部署工具安装，直接在 `providers.<id>.transport.argv` 中填写其绝对路径即可。本地 raw 扩展管理详情见 [Provider bundle](../../../developer-guide/zh/aw/reference/packages.md)。

<a id="创建配置"></a>
<a id="启动并验证"></a>

## 配置并开始使用

1. 按[快速入门](index.md#2-生成配置)生成空策略初始配置、启动 Qoder、验证工具调用并停止服务。
2. 需要启用 Provider 时，继续阅读 [Tokenless](tokenless.md)、[安全检查](security.md)或 [ws-ckpt 工作区快照](../../../../providers/ws-ckpt/README_zh.md#安装-provider-归档)。
3. 配置其他 Agent 见[配置与启动](configuration.md)，完整命令参数见 [CLI 命令参考](cli-reference.md)。
