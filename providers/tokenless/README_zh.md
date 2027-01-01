# Tokenless Provider

[English](README.md)

`Tokenless` Provider 将 Tokenless CLI 接入 Linux 上的 AW，提供工具输出压缩和更短的命令建议。
本目录维护 AW 桥接程序（`aw-provider-tokenless`），Tokenless CLI 后端由 `src/tokenless` 提供。

## 构建、安装与测试

在 Linux 的仓库根目录依次执行以下步骤：

1. 编译桥接程序。

   ```bash
   make -C providers/tokenless build
   ```

2. 暂存安装到目标根目录。省略 `DESTDIR` 可按当前权限直接安装；设置 `AWPRJ` 可为私有路径添加命名空间。

   ```bash
   make -C providers/tokenless install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
   ```

   安装只复制桥接程序（`aw-provider-tokenless`）、示例、私有 schema 和文档，不安装 Tokenless CLI 后端。

3. 运行 Provider 测试。

   ```bash
   cargo test --locked --manifest-path providers/tokenless/Cargo.toml
   ```

   确认 `cargo test` 返回 `0 failed`。

运行时在 `providers.tokenless.transport.argv` 中填写 `aw-provider-tokenless` 的绝对路径。
独立归档构建步骤见[源码构建指南](../../contribute/zh/aw/building.md)。

## 维护信息与参考

- 维护人：`@kongche-jbw`（[CODEOWNERS](../../.github/CODEOWNERS)）
- 许可证：[Apache-2.0](../../LICENSE)
- 后端源码：[tokenless](../../src/tokenless/README_zh.md)
- 完整配置与运维：[Tokenless Provider 指南](../../docs/developer-guide/zh/aw/providers/tokenless.md)
- 配置示例：[aw.yaml](examples/aw.yaml) · [协作与分发约定](../README_zh.md)
