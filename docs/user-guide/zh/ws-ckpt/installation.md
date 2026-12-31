# 安装 ws-ckpt

[English](../../en/ws-ckpt/installation.md)

在 Linux（x86_64 或 aarch64）上安装服务和 CLI。已安装时，可返回
[快速入门](index.md)创建第一个检查点。

## 安装

### 方式一：anolisa CLI（推荐）

```bash
sudo anolisa --install-mode system install ws-ckpt
```

### 方式二：YUM（Alinux，需配置 ANOLISA YUM 源）

```bash
sudo yum install ws-ckpt
```

| RPM | 内容 |
|---|---|
| `ws-ckpt` | 兼容聚合包：对下列三个包的精确 version/release 依赖 |
| `ws-ckpt-core` | CLI、daemon、配置、服务 unit 和生命周期、许可证及文档 |
| `ws-ckpt-plugins` | OpenClaw/Hermes bundle 及检测、注册、卸载脚本；依赖同版本 core |
| `ws-ckpt-skills` | 内置 checkpoint skill；依赖同版本 core |

只需要服务和 CLI 时，选择 `sudo yum install ws-ckpt-core`，按需添加 plugins
或 skills。core 安装会 enable/restart 服务，随后用
`systemctl status ws-ckpt.service` 确认状态。框架插件仍由实际 Agent 用户另行注册。
本地 RPM 通过 `yum install /absolute/path/to/matching-rpms/*.rpm` 在同一事务中
安装或升级，目录内应只放匹配 version/release 的产物集合。

### 方式三：源码编译（开发者）

在 Linux 的仓库根目录执行：

```bash
make -C src/ws-ckpt build
```

可执行文件位于 `src/ws-ckpt/src/target/release/ws-ckpt`。构建完成后，如需安装到系统：

```bash
sudo make -C src/ws-ckpt install
```

`make install` 只复制已构建的文件，不启用或启动服务，也不注册 Agent 插件。
默认安装前缀为 `/usr/local`，CLI 位于 `/usr/local/bin/ws-ckpt`；可用
`make -C src/ws-ckpt layout` 查看实际布局，并确保相应的 `bin` 目录在 `PATH` 中。
要启用并启动服务（已有服务会重启），执行：

```bash
sudo systemctl daemon-reload
sudo systemctl enable ws-ckpt.service
sudo systemctl restart ws-ckpt.service
```

## 确认安装结果

```bash
systemctl status ws-ckpt.service
ws-ckpt status
```

确认服务正在运行，且 CLI 可以连接 daemon。启动失败时，参见
[服务启动失败](troubleshooting.md#服务启动失败)。

安装软件包不等于完成框架插件注册。如需自动检查点和 Agent 工具，请继续阅读
[Agent 接入](framework-integration.md#插件安装)。

[返回快速入门](index.md)
