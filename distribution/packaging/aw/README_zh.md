# AW 归档组包

[English](README.md)

从干净的 Linux Git 检出构建独立的 AW core 归档、Provider 扩展归档、匹配候选 SDK 集合与离线 RPM。
后端可执行文件（`agent-sec-core`、`tokenless` 和 `ws-ckpt`）由各组件独立交付；AW 包只包含 AW core CLI 和 Provider 桥接程序。

## 目录结构

```text
aw/
├── build.sh, build.py             # 编译选定的 AW/Provider 工作区
├── package.py                     # 装配独立归档和 SHA256SUMS
├── rpm_source.py                  # 生成确定性的 RPM Source0/Source1 与匹配 SDK
├── common.py                      # 有界子进程、取消与复制
├── core.Makefile                  # 归档安装入口，复用 AW install.mk
├── build-integration.sh           # 验收时显式构建后端的入口
├── integration.py                 # 构建 sec-core、Tokenless 和 ws-ckpt
├── templates/                     # 使用显式程序路径的策略数据
└── tests/                         # 构建选择、归档及安装夹具
```

## 构建独立归档

前提条件：位于单一未变更提交的干净 Linux Git 工作树、Rust 1.97.1、Python 3.9+，以及一个绝对路径的空输出目录。

1. 显式指定 `VERSION`、`COMPONENTS`（空格分隔的 `core`、`sec-core`、`tokenless`、`ws-ckpt`）和 `OUTPUT` 执行组包。

   ```bash
   make -C distribution aw-packages VERSION=0.3.1 \
     COMPONENTS='core sec-core tokenless ws-ckpt' OUTPUT="$PWD/target/aw-packages"
   ```

   `VERSION` 只用于标记产物版本，不会切换源码提交。

2. 校验生成的归档摘要。

   ```bash
   cd target/aw-packages
   sha256sum -c SHA256SUMS
   ```

   确认每个归档条目均输出 `OK`。

### 归档内容与模板变量

| 归档 | 包含内容 | 安装入口 |
| --- | --- | --- |
| `core` | `bin/aw`、安装 Makefile、许可证与源码元数据 | `make PREFIX=... AWPRJ=... DESTDIR=... install` |
| `sec-core`、`tokenless`、`ws-ckpt` | `package.json`、`payload/` 下的桥接程序与私有资源、策略模板（不含后端二进制） | 已安装的 `aw` CLI（`aw install --bundle ...`） |

策略模板使用 `PROVIDERS_DIR`（已安装的各 Provider 目录的根路径），并按需使用 `SEC_CORE_CLI`、`TOKENLESS_CLI`、`WS_CKPT_CLI` 和 `SOCKET`。支持 `AWPRJ` 命名空间和分离的 core/Provider 前缀。

原生集成验收需要准备后端二进制时，使用单独入口（普通组包不会触发该目标）：

```bash
make -C distribution aw-integration-backends BACKENDS='sec-core tokenless ws-ckpt'
```

更多说明见[源码构建指南](../../../contribute/zh/aw/building.md)和[安装指南](../../../docs/user-guide/zh/aw/installation.md)。

## 构建并校验匹配候选 SDK

前提条件：完整 Git 提交 SHA、空输出目录、Node 22+、Python 3.11+，且已预装 `pip`、`setuptools` 和 `wheel`（全程离线构建）。

`sdk_candidate.py` 从单一 Git archive 构建 8 个匹配的 npm 和 wheel 制品（忽略未提交的本地修改），并拒绝核心包内混入任何框架私有桥接代码：
`@anolisa/aw-sdk`、`@anolisa/aw-sdk-qoder`、`@anolisa/aw-sdk-pi`、`@anolisa/aw-sdk-deepseek-harness`、`@anolisa/aw-sdk-openclaw`、`anolisa-aw-sdk`、`anolisa-aw-sdk-claude` 和 `anolisa-aw-sdk-qwenpaw`。

1. 构建 8 包候选集合及 `aw-sdk-candidate/v4` 收据。

   ```bash
   python3 distribution/packaging/aw/sdk_candidate.py build \
     --repo "$PWD" --candidate <full-commit-sha> --output "$PWD/target/sdk-candidate"
   ```

   若构建失败或被取消，脚本会自动回滚本次已暂存文件，输出目录可直接重试。

2. 重新构建 `<full-commit-sha>` 并逐项核营收据与包内文件。

   ```bash
   python3 distribution/packaging/aw/sdk_candidate.py verify \
     --repo "$PWD" --candidate <full-commit-sha> \
     --receipt "$PWD/target/sdk-candidate/sdk-candidate.json"
   ```

   核验会比对文件名与包内文件内容（忽略归档时间戳）。历史 `v1`（2 包）、`v2`（6 包）和 `v3`（7 包）收据需使用原候选提交对应的脚本核验。

3. （可选）为 `verify` 追加四个 `--rpm /absolute/path/package.rpm` 参数，同时检查 AW 与三个 Provider RPM（需已安装 `rpm`、`rpm2cpio`、`cpio` 和 Bash）。
   - 包内 `source.json` 的 `source_commit`（归档格式）或 `commit`（原生 RPM 格式）须匹配 `<full-commit-sha>`；两者共存时须一致。
   - 四个 RPM 的版本、release 与架构须完全一致。
   - 请另行留存离线 RPM 构建日志及源码/vendor 摘要；收据核验不能替代二进制复现、安装测试或运行时验收门禁。

## 构建离线 RPM

从干净的 Git 提交离线构建携带同源 `/usr/share/aw/sdk/` 离线 SDK、`sdk-candidate.json` 和 `source.json` 的核心及 Provider RPM（`aw`、`aw-provider-sec-core`、`aw-provider-tokenless`、`aw-provider-ws-ckpt`）：

```bash
./scripts/rpm-build.sh aw
```

`aw-provider-ws-ckpt` 依赖配套的 AW RPM 和提供受保护快照的 `ws-ckpt-core >= 0.8.0`。如需在对话中控制自动快照，请另装 `ws-ckpt-skills`。

`rpm_source.py` 直接从候选提交读取已准入的 AW 与配套 Provider 工作区，将匹配的 SDK 制品打入 `Source0`（`aw-<version>.tar.gz`），并将 Cargo 依赖离线打包到 `Source1`（`aw-<version>-vendor.tar.gz`），供 `rpmbuild` 按 `src/aw/packaging/rpm/aw.spec.in` 全程断网构建。

暂存工具先渲染 spec 并检查所有选定的目标文件，再开始替换。若其他发布进程持有输出目录锁，
工具会立即报出被占用的目录并退出。请等目录解锁后重试。

每次重命名只替换一个文件。`SOURCES/` 和 `SPECS/` 可能位于不同的文件系统，
整套文件无法原子切换，也没有读隔离。发布期间，读取者可能同时读到新旧文件。
遇到可捕获的写入错误时，工具会尝试按相反顺序撤销已完成的替换。若恢复失败，
请先检查报错中列出的恢复目录，再重试。这些目录位于相应输出目录下，名称为 `.aw-rpm-stage-*`。
