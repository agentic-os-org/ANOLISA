# 内核开发资源

## 资源列表

| 资源 | 地址 | 说明 |
|------|------|------|
| Linux 内核源码 | https://github.com/torvalds/linux | GitHub 镜像 |
| 内核官方文档 | https://www.kernel.org/doc/html/latest/ | 最新版内核文档 |
| 内核源码下载 | https://cdn.kernel.org/pub/linux/kernel/ | 官方正式/稳定版 `.tar.xz` tarball |
| 内核 RC 快照下载 | https://git.kernel.org/torvalds/t/ | 主线 `-rc` 候选版本 `.tar.gz` 快照 |
| 驱动开发指南 (LDD3) | https://lwn.net/Kernel/LDD3/ | Linux Device Drivers 第三版 |
| Alinux4 软件仓库 (x86_64) | https://mirrors.aliyun.com/alinux/4/updates/x86_64/os/Packages/ | 阿里云 Alinux4 包仓库 |
| Alinux4 软件仓库 (aarch64) | https://mirrors.aliyun.com/alinux/4/updates/aarch64/os/Packages/ | 阿里云 Alinux4 包仓库 |
| Alinux4 官方文档 | https://www.alibabacloud.com/help/zh/alinux | 阿里云操作系统文档 |

## 示例 Makefile 日志

`examples/*/Makefile` 的 `status` 和 `log` 目标通过 `examples/dmesg_filter.sh` 按模块名过滤 `dmesg` 输出，分别保留最近 10/20 条匹配日志。模块名必须匹配 `^[A-Za-z0-9_][A-Za-z0-9_-]*$`，带连字符的模块名同时匹配原始名称与将 `-` 规范化为 `_` 后的内核日志名称；行数必须为正整数（`1`–`2147483647`，不接受前导零）；非法参数会在运行 `dmesg` 前报错并以退出码 `2` 结束。`dmesg` 读取失败时，目标会向 stderr 报告 `Error: Failed to read kernel logs (dmesg exited <code>)` 并以非零状态退出，不再把失败误报为空日志提示（`No recent logs found` / `No logs found`）；过滤管道（`awk`/`tail`）失败时报告 `Error: Failed to filter kernel logs (pipeline exited <code>)` 并以非零状态退出。
