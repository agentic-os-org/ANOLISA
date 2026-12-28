# Kernel Development Skill - Alinux4

阿里云 Alinux4 操作系统内核研发自动化 Skill。

## 功能特性

✅ **依赖检测与安装** - 自动检测并安装内核开发所需的软件包  
✅ **工具链安装** - 安装编译器（gcc）、make、kmod 等开发工具  
✅ **内核 devel 包安装** - 下载并安装当前系统内核的 devel 包  
✅ **Module 编译测试** - 测试编译示例内核 module  
✅ **示例代码生成** - 一键生成可编译的内核 module  

## 快速开始

### 1. 准备开发环境

以下步骤支持 Alinux4，并可在 Debian 和 Ubuntu 上使用 `apt-get`（运行 `setup.sh` 时按提示确认继续，或参见 [模块开发依赖安装步骤](SKILL.md#安装模块开发依赖)）。

```bash
cd kernel-dev

# 一键搭建环境（推荐，需 root）
sudo ./scripts/setup.sh

# 分步执行
./scripts/check-env.sh          # 检查环境依赖
sudo ./scripts/install-deps.sh  # 安装缺失依赖
./scripts/verify-env.sh         # 验证环境（含测试编译）
```

### 2. 创建第一个内核模块

```bash
# 使用内置示例模块（自定义模块见 SKILL.md）
cd examples/hello_module

# 编译和加载
make
sudo make install

# 查看日志
dmesg | tail

# 卸载
sudo make unload
```

### 3. 手动搭建环境（学习用）

```bash
# 安装依赖包（包含 kmod）
sudo yum install -y gcc gcc-c++ make binutils \
  flex bison elfutils-libelf-devel openssl-devel ncurses-devel \
  dwarves perl python3 git kmod

# 安装内核 devel 包
sudo yum install kernel-devel-$(uname -r) kernel-headers-$(uname -r)

# 验证安装
gcc --version && ls /lib/modules/$(uname -r)/build
```

## 主要脚本

| 脚本 | 功能 | 使用场景 |
|------|------|---------|
| `scripts/setup.sh` | 一键搭建开发环境（支持 Alinux4/Debian/Ubuntu） | 首次配置（需 root） |
| `scripts/check-env.sh` | 检查环境依赖 | 诊断缺失的依赖/工具链 |
| `scripts/install-deps.sh` | 自动安装依赖 | 安装或补齐依赖（需 root） |
| `scripts/verify-env.sh` | 全面验证环境（含测试编译，支持 Alinux4/Debian/Ubuntu） | 确认环境可编译模块 |
| `scripts/build-kernel.sh` | 内核编译自动化（SRPM/Upstream） | 编译/安装内核 |
| `scripts/test-module.sh` | 自动化测试内核模块（解析示例 `DEVICE_NAME`/`PROC_NAME` 条目） | 加载/卸载示例模块 |

## 支持的 Module 类型

- **basic** - 基础模块（Hello World）
- 更多类型可通过修改模板实现

## Alinux4 系统要求

- **操作系统**: Alinux4 (alnx4)
- **内核版本**: 6.6.102-5.2.alnx4.x86_64
- **内存**: 至少 2GB（推荐 4GB+ 用于内核编译）
- **磁盘**: 至少 5GB 可用空间
- **权限**: 需要 root 权限

## 依赖包

核心依赖会自动安装：

```bash
gcc, gcc-c++, make, binutils
flex, bison
elfutils-libelf-devel, openssl-devel, ncurses-devel
dwarves, perl, python3, kmod
```

可选工具：

```bash
git, ccache, dwarves, wget, curl
```

> 注意：Alinux4 仓库不提供 `ccache` 包（仅有 `ccache-swig`，安装的是 `/usr/bin/ccache-swig`，而非 `/usr/bin/ccache`）。如需使用 ccache，请自行单独安装。

## 故障排查

### 常见问题

**Q: 缺少内核头文件**

```bash
# 从 Alinux4 仓库安装
sudo yum install kernel-devel-$(uname -r) kernel-headers-$(uname -r)

# 或访问仓库页面下载
# https://mirrors.aliyun.com/alinux/4/updates/x86_64/os/Packages/
```

**Q: GCC 版本不兼容**

```bash
sudo yum reinstall gcc gcc-c++
```

**Q: 编译时内存不足**

```bash
make -j2  # 减少线程数
```

**Q: insmod 失败 - 无效格式**

```bash
# 检查版本匹配
uname -r
modinfo hello_module.ko | grep vermagic

# 重新编译
make clean && make
```

**Q: 缺少 kmod 工具**

```bash
sudo yum install kmod
```

## 项目结构

```
kernel-dev/
├── SKILL.md                      # Skill 详细文档
├── README.md                     # 本文件
├── docs/                         # 故障排查、模块签名、编译性能
├── examples/                     # 示例内核模块（hello/param/proc/char_device）
├── references/                   # Alinux4 仓库与内核资源参考
└── scripts/                      # 环境搭建、编译、验证、测试脚本
```

## 最佳实践

### 1. 使用 ccache 加速编译

> 注意：ccache 为可选工具，Alinux4 仓库不提供 `ccache` 包（仅有 `ccache-swig`，安装的是 `/usr/bin/ccache-swig`，而非 `/usr/bin/ccache`）；仅在已单独安装 ccache 时使用以下配置。

```bash
export CC="ccache gcc"
export CXX="ccache g++"

# 编译速度提升 5-10 倍
```

### 2. 保存内核配置

```bash
cp /boot/config-$(uname -r) .config.backup
```

### 3. 版本控制

```bash
git init
git add .
git commit -m "Initial kernel module"
```

### 4. 配置 Alinux4 仓库

```bash
# 确保仓库配置正确
cat /etc/yum.repos.d/alinux4.repo

# 刷新缓存
yum makecache
```

## 参考资源

- [Skill 详细文档](SKILL.md)
- [Alinux4 官方文档](https://www.alibabacloud.com/help/zh/alinux)
- [Alinux4 软件仓库](https://mirrors.aliyun.com/alinux/4/updates/x86_64/os/Packages/)
- [内核编译指南](https://www.kernel.org/doc/html/latest/admin-guide/quickstart.html)
- [Linux 设备驱动](https://lwn.net/Kernel/LDD3/)

---

**适用版本**: Alinux4 (alnx4)  
**内核版本**: 6.6.102-5.2.alnx4.x86_64  
**dist 字段**: alnx4  
**最后更新**: 2026-03-16

## 排查 setup.sh 的构建目录错误

如果第 5 步提示 `Kernel build directory path must not contain newlines or control characters`，
请同时检查 `KERNEL_BUILD_DIR` 和符号链接指向的实际目录，包括各级父目录。
未设置该变量时，默认的 `/lib/modules/<内核版本>/build` 链接也会接受相同检查。

[构建目录路径校验与排查](references/setup-input-validation.md) 提供了只读的 Bash 检查命令，
可用来识别隐藏的换行符，无需再次安装软件包。
