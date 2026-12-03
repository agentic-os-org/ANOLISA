# 从源码构建 AW

[English](../../en/aw/building.md)

在 Linux x86_64 或 aarch64 上构建 AW 和 Provider 桥接程序。预构建归档见
[安装 AW](../../../docs/user-guide/zh/aw/installation.md)。

## 构建环境

安装 [rustup](https://www.rust-lang.org/tools/install)、各 workspace 的
`rust-toolchain.toml` 固定的 Rust 工具链、Python 3.11+，并为 AW 检查准备 Node.js。
Ubuntu / Debian 编译依赖如下：

```bash
sudo apt-get update
sudo apt-get install -y git build-essential pkg-config libssl-dev python3
```

未缓存的 Cargo 依赖需要联网下载。构建环境须匹配目标架构和兼容的 glibc。
后端组件有各自的构建要求，AW 与 Provider 目标不构建后端。

## 构建和安装组件

从仓库根目录按需构建：

```bash
make -C src/aw build
make -C providers/agent-sec-core build
make -C providers/tokenless build
```

每个目标只从自己的锁定 Cargo workspace 构建对应 release 二进制。
`CARGO_TARGET_DIR` 选择产物目录，默认是各组件自己的 `target/`。
安装只消费预构建文件，不重新编译：

```bash
make -C src/aw install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
make -C providers/agent-sec-core install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
make -C providers/tokenless install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
```

`DESTDIR` 增加临时根目录；省略后按调用者权限直接安装到 `PREFIX`。目标不会自动
调用 `sudo`、创建 AW 包记录、注册 Hook 或启动服务。可通过 `BINARY` 选择已构建程序。

| 组件 | `PREFIX` 下的文件 |
| --- | --- |
| AW | `bin/aw`；`share/doc/aw/` |
| sec-core Provider | `libexec/aw/providers/sec-core/aw-provider-sec-core`；`share/aw/providers/sec-core/{schemas,examples}/`；`share/doc/aw-provider-sec-core/` |
| Tokenless Provider | `libexec/aw/providers/tokenless/aw-provider-tokenless`；`share/aw/providers/tokenless/examples/`；`share/doc/aw-provider-tokenless/` |

`AWPRJ` 默认为空。例如 `AWPRJ=anolisa` 会在私有程序和资源路径的 `aw/` 前、
文档路径的 `doc/` 前增加该命名空间，不改变 `bin/aw`。可按需覆盖 `BINDIR`、
`LIBEXECDIR`、`DATADIR`、`DOCDIR`。运行配置须显式指定最终 Provider 程序路径，
安装路径不会自动被发现。

## 构建独立归档

使用干净源码工作树和空的绝对输出目录：

```bash
make -C distribution aw-packages VERSION=0.2.3 COMPONENTS='core sec-core tokenless' \
  OUTPUT="$PWD/target/aw-packages"
cd target/aw-packages
sha256sum -c SHA256SUMS
```

`COMPONENTS` 显式列表选择独立归档：

| 条目 | 归档 | 内容 |
| --- | --- | --- |
| `core` | `aw-core-0.2.3-linux-<arch>.tar.gz` | `bin/aw`、普通安装 Makefile、来源和许可证文档 |
| `sec-core` | `aw-provider-sec-core-0.2.3-linux-<arch>.tar.gz` | Provider `package.json`、桥接 payload、schema、示例和配置模板 |
| `tokenless` | `aw-provider-tokenless-0.2.3-linux-<arch>.tar.gz` | Provider `package.json`、桥接 payload、示例和配置模板 |

选择一个或多个条目，不使用 `all` 或组合归档。`VERSION` 标记产物版本，不选择
源码 tag。`distribution/packaging/aw/` 负责归档装配与具体模板。后端程序由自己的
core 包交付；原生验收使用独立 `aw-integration-backends` 目标构建所选后端，
这些文件不进入 AW 归档。

## 验证安装

在 Linux 上执行 `python3 src/aw/scripts/check.py`，完成普通离线契约检查。
再按[安装](../../../docs/user-guide/zh/aw/installation.md)配置已安装的 Agent 并启动。
安装后端 core 组件后，分别验证[安全检查](../../../docs/user-guide/zh/aw/security.md)
与 [Tokenless](../../../docs/user-guide/zh/aw/tokenless.md) 的真实效果。
只安装 Provider 文件不会启用它。

其他组件使用[仓库构建指南](../../../docs/user-guide/zh/getting-started/building.md)。

SDK wheel 构建与离线安装测试还需要打包工具：

```bash
python3 -m pip install setuptools==68.1.2 wheel==0.42.0
python3 -m pip wheel --no-build-isolation --no-deps src/aw/sdk/python --wheel-dir src/aw/target/sdk-package
```

## 手动发布前验收

在 **Actions → before release → Run workflow** 选择待测分支或标签和场景。
运行摘要列出实际提交和各框架结果。测试同学可在功能变更后或打标签前手动运行。
版本 PR 和标签发布各自独立运行。

选择 `all` 验收六个框架，选择 `offline` 验收五个本地框架，也可以只复测一个框架。

### 工具输出脱敏

默认场景 `tool-after` 核对 sec-core Provider 调用和下游结果。普通文本须原样保留，合成卡号须替换为
`[REDACTED_CARD:1111]`，两侧文本须完整保留。

五个框架在断网容器中使用本地模型端点。Qoder 使用已有的
`QODER_PERSONAL_ACCESS_TOKEN` Actions Secret 在线运行，核对原生工具结果和模型复述。
勾选 `token_plan` 后，工作流还会把各本地框架已通过校验的合成掩码文本交给阿里云
Token Plan 复述。API Key 存入 `TOKEN_PLAN` Actions Secret。

### 冷启动配对测试

选择 `cold-start` 和配对次数。默认两对，交换原生与 AW 的启动顺序。需要更多样本时可选八对。
Qoder 需要独立登录。冷启动无需 Token Plan。跨提交比较时建议使用同一台空闲 runner。

每次用新容器启动应用，限 1 CPU、2 GiB 内存，宿主页缓存可保留。
镜像准备和安装完成后，从应用进程启动开始计时。AW 组使用 release 构建和脱敏场景同一份工具策略，
提前启动 AW 与 sec-core 服务，在应用就绪后按 PID 挂载。

摘要以毫秒展示应用就绪、AW 挂载、从启动到首会话就绪的耗时中位数。
增量先在每对内用 AW 耗时减去原生耗时，再取中位数，正值表示额外等待。
下载 `aw-cold-start` 产物可查看运行顺序、计时终点和逐次数据。配对缺失会导致任务失败，耗时仅作观察。

| 框架 | 应用就绪 | 首会话就绪 |
|---|---|---|
| Pi | Worker 就绪 | Agent 会话创建完成 |
| DeepSeek Harness | Cordis 就绪 | Agent 创建并进入任务 |
| Codex | app-server 初始化完成 | 线程创建完成 |
| Hermes | Gateway 就绪 | 会话创建完成 |
| QwenPaw | 插件接口首次成功响应。随后等待 AW 插件加载的时间单列在 JSON 的 `pre_attach_wait_ms` | 首次聊天请求到达本地模型 |
| Qoder | WarmQuery 返回 | 可提交请求，AW 组包含 admission 准备 |

### Runner 配置

维护者在仓库变量 `AW_SDK_REPOSITORY` 中填写 ACR 私库路径，省略协议、标签和摘要。
工作流固定镜像摘要。通过 `AW_BEFORE_RELEASE_RUNNER` 选择可信的 Linux x86_64 runner，
默认标签为 `anolisa-k8s-general-ci-x64`。runner 需要 Docker、私库只读拉取权限、Rustup
及原生编译工具。使用凭据时选择可信分支或标签。

## GitHub Release

在 `main` 的待发布提交上推送 `aw/vX.Y.Z`。标签工作流检查提交归属和包版本，
构建三个 Linux x86_64 归档和配套 SDK，核验包收据与校验和。工作流在临时目录安装 AW 和两个
Provider，检查安装记录、可执行文件和示例配置，再用安装后的 AW 验证 wheel 和 npm 包的 SDK 协议。
夜间任务覆盖后端集成。
`release` 环境审批通过后，GitHub 发布已验证的产物，附带 `SHA256SUMS` 和 `sdk-candidate.json`。

如需预览发版包，在打标签前为 `main` 上的待发布提交手动运行 **Release / AW**。预览产物保留 28 天。
原生框架和常驻容器矩阵的夜间与手动验收见[集成测试](testing.md#集成与常驻容器)。
