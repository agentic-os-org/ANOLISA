---
name: kernel-dev
version: 1.0.0
description: Linux 内核研发自动化技能。支持在 Alinux4、Debian 和 Ubuntu 上检查和安装内核模块开发依赖，准备上游内核编译工具。提供 Alinux4 SRPM 编译流程、驱动模块开发示例和测试步骤。适用于 x86_64 和 aarch64。
layer: core
lifecycle: production
---

# Kernel Development - Linux 内核研发自动化

## 核心定位

**五大功能：**
1. **依赖检测与安装** - 自动检测并安装内核开发所需的软件包
2. **工具链安装** - 安装编译器（gcc）、make、git 等开发工具
3. **内核头文件安装** - 安装与运行内核版本匹配的开发包
4. **内核编译** - 支持两种编译方法：
   - **SRPM 方法**：Alinux4 官方内核，输出 RPM 包，适合生产环境
   - **Upstream 方法**：kernel.org 最新内核，编译快速，适合新特性测试
5. **Module 编译测试** - 测试编译示例内核 module

**支持架构：**
- `x86_64` — Intel/AMD 64 位服务器
- `aarch64` — ARM 64 位服务器（如倚天 710）

**重要约束：**
- 🔒 需要 root 权限执行内核相关操作
- 📦 仅Linux操作系统（`setup.sh` / `check-env.sh` / `verify-env.sh` 共用 `scripts/packages.sh` 的 `read_os_release_field()` / `read_alinux_os_name()` 读取 `/etc/os-release`，支持无引号、单/双引号与后赋覆盖，按 `PRETTY_NAME` → `NAME` → `Alinux4` 回退；非 Alinux 无交互 EOF 时 `setup.sh` 会报错退出）
- `setup.sh`、`check-env.sh`、`install-deps.sh` 和 `verify-env.sh` 共用 `scripts/packages.sh` 中的 `is_alinux_os_release()`。函数只检查下列大写身份字段各自的最后一次赋值，忽略注释、`VERSION` 和 `HOME_URL` 等其他字段。
  - `ID` 和 `VARIANT_ID` 按完整值匹配，`ID_LIKE` 按空白分隔的完整标识匹配。`alinux` 和 `alnx` 不区分大小写，可带数字版本，如 `Alinux4`、`alnx4.0`。`ID_LIKE="rhel alinux"` 可匹配，`ID=almalinux` 和 `ID=alinux-clone` 均不匹配。
  - `NAME`、`PRETTY_NAME` 和 `VARIANT` 按独立词匹配，`CPE_NAME` 按冒号分隔的完整字段匹配。独立词两侧可以是空格、括号、连字符、斜杠、逗号或方括号等非字母、数字或下划线字符，例如 `Alibaba Cloud Linux (alinux) 4.0`、`Cloud-ALNX4`、`[Alinux] 4` 可匹配，`AlmaLinux 9.5` 和 `AlinuxBox` 不匹配。
  - 只要 `ID`、`ID_LIKE`、`VARIANT_ID` 或 `CPE_NAME` 中有非空值，就以这些明确身份字段为准，不再参考显示名称。例如 `ID=almalinux` 搭配 `PRETTY_NAME="AlmaLinux (Alinux-compatible)"` 不匹配，`setup.sh` 仍会要求确认。
- `setup.sh` 的 build 目录校验与 `check-env.sh`/`install-deps.sh` 对齐：目录不可搜索（缺 `-r`/`-x`）、Kbuild `Makefile` 不可读或软链断裂时输出明确诊断并以非 0 退出，不再打印 `Setup Complete`；与 `73c0ffaaf`（只修了 check-env.sh）的判定一致；`install-deps.sh` 在更新包索引和安装软件包之前先校验 `KERNEL_BUILD_DIR`，含控制字符时直接以非 0 退出，不调用包管理器。`build-kernel.sh` 复用的内核源缓存同样要求目录可读可搜索、`Makefile` 可读，否则从已缓存 tarball 重新解压
- `setup.sh` 用 `printf` 原样打印检测到的 gcc、make、kmod 版本行和不支持的架构名，不会把其中的反斜杠转义解释为控制字符；版本输出里的 `\c`、`\n` 或反斜杠转义的 ANSI 序列不会截断状态行或注入终端控制字符
- 刷新上游内核源码时，脚本先在临时目录内解压并检查 `Makefile`，再替换不完整的旧目录。解压时不会进入 `CDPATH` 指向的其他 `unpack` 目录。解压失败时旧目录保持原样。如果替换失败且无法自动恢复，请按错误信息给出的路径找回旧目录中的 `.config` 等文件。替换成功后旧目录会被清理，请事先备份本地修改。
- `verify-env.sh` 在 Step 4 拒绝含控制字符的 `KERNEL_BUILD_DIR`，以及符号链接目标路径中的控制字符（命中时以同一条消息失败，不再打印解析后的路径），并在构建目录缺失、软链断裂、不是目录、不可访问或 Kbuild `Makefile` 缺失/不可读时跳过 Step 8 编译；`setup.sh` 和 `check-env.sh` 同样拒绝解析后的符号链接目标路径中的控制字符（`setup.sh` 向 stderr 报同一条消息并以状态 1 退出，`check-env.sh` 将构建目录标记为缺失且无效并在摘要中报告）；Step 4 用 `cd -P` 解析构建目录，并将同一物理路径用于 Step 8 试编译；Step 8 通过环境变量向静态 `Makefile` 传入 `KERNEL_DIR` 与 `M`（并对 `M` 中的 `$` 转义），避免路径中的 Make/Shell 元字符被求值或截断
- `packages.sh` 为 `make`、`rpmbuild` 与 `sudo` 提供包装函数，在子 shell 中清除 `MAKEFLAGS`、`GNUMAKEFLAGS`、`MFLAGS`、`MAKEFILES`、`MAKEOVERRIDES`、`MAKELEVEL` 和 `MAKE` 后再调用真实命令，避免调用方的 make 环境把 `verify-env.sh` / `build-kernel.sh` 的内部编译变成 dry-run 或重定向到其他 makefile；`PATH`、`TMPDIR` 与调用方环境保持不变
- ⚠️ 内核编译会消耗大量系统资源（建议至少 4GB 内存）
- ⏱️ 编译时间：SRPM 方法 1-3 小时，Upstream 方法 30-60 分钟

---

## 快速开始

### 安装模块开发依赖

在 `kernel-dev` 目录中运行以下命令。Debian 和 Ubuntu 使用 `dpkg-query` 检查软件包，
使用 `apt-get` 更新索引并安装依赖。Alinux4 使用 `rpm` 检查软件包，使用 `dnf` 或 `yum` 安装依赖。
`setup.sh`、`install-deps.sh`、`check-env.sh` 与 `verify-env.sh` 共用 `scripts/packages.sh` 的包管理器检测、软件包列表与安装/重装命令，在 Alinux4、Debian 和 Ubuntu 上均可配置并验证依赖与编译环境（非 Alinux 主机运行 `setup.sh` 时仍会先提示确认）。在 Debian 和 Ubuntu 上，安装脚本统一安装 `dwarves`（兼容 Debian 11 / Ubuntu 20.04/22.04，并在 Debian 12+ / Ubuntu 23.04+ 上通过过渡包拉取 `pahole`），`check-env.sh` 与 `verify-env.sh` 检查 `dwarves` 时同时认可已安装的 `dwarves` 或 `pahole`。

```bash
sudo ./scripts/install-deps.sh
./scripts/check-env.sh
./scripts/verify-env.sh
```

检查成功时，脚本显示 `All dependencies are installed!`。如果软件仓库缺少与运行内核匹配的
`linux-headers-$(uname -r)` 或 `kernel-devel-$(uname -r)`，请先从内核提供方获取对应的开发包。
缺失的内核开发包与构建目录不会在安装提示中重复列出同一个内核开发包。

### 编译内核（可选）

SRPM 编译会将指定的并行数传给 RPM 的 `_smp_build_ncpus` 和 `_smp_mflags` 宏。
如果 spec 自行指定并行数，则以 spec 的设置为准。

`build-kernel.sh` 会单独安装编译工具。软件包索引更新或依赖安装失败时，脚本退出并跳过编译。
`build-kernel.sh upstream` 对稳定/正式版本（`X.Y` / `X.Y.Z`）从 `cdn.kernel.org/pub/linux/kernel/v<major>.x/` 下载 `.tar.xz`，对主线候选版本（`X.Y-rcN`，`N >= 1`）从 `git.kernel.org/torvalds/t/` 下载 `.tar.gz` 快照并复用对应缓存压缩包；检测到 `ccache` 时会在 `make` 命令行传入 `CC="ccache ${CROSS_COMPILE:-}gcc"`（避免 Kbuild 顶层 `Makefile` 覆盖环境变量 `CC`）；使用 `current` 配置复用 `$BOOT_CONFIG_DIR/config-$(uname -r)`（默认 `/boot`）时，会自动清空上游源码树中不存在的 `CONFIG_SYSTEM_TRUSTED_KEYS` 和 `CONFIG_SYSTEM_REVOCATION_KEYS` 发行版证书路径，同时保留实际存在的证书文件；使用 `menuconfig` 时，脚本会在安装依赖和下载源码前检查标准输入与标准输出是否为交互式终端（TTY），并直接连接终端运行 `make menuconfig`（不经过 `tee` 管道），非交互场景请改用 `defconfig`、`tinyconfig` 或 `current`。
安装内核（`./scripts/build-kernel.sh install <srpm|upstream> [version]`）时，脚本会自动选择系统已安装的 GRUB 更新命令（Alinux4/RPM 使用 `grub2-mkconfig -o /boot/grub2/grub.cfg`，Debian/Ubuntu 使用 `update-grub` 或 `grub-mkconfig -o /boot/grub/grub.cfg`），若均不存在则报错退出；安装上游内核时若设置了 `KBUILD_OUTPUT` 或 `KCONFIG_CONFIG`，脚本会在 `make` 命令行显式传递 `O=...` 与 `KCONFIG_CONFIG=...`，避免 `sudo` 默认 `env_reset` 清除环境变量而误安装源码树内的构建；构建与安装路径支持通过 `OUTPUT_DIR`、`WORK_DIR` 和 `LOG_FILE` 环境变量覆盖。

这三个变量以及 `KBUILD_OUTPUT`、`KCONFIG_CONFIG` 的相对路径以启动脚本时所在的目录或源码目录为准，`~/` 前缀展开为 `$HOME`。请提前创建日志的父目录。例如，指定 `LOG_FILE=./build.log` 后，在同一目录用相同设置运行 `./scripts/build-kernel.sh status` 即可查看日志。

上游内核配置明确关闭 `CONFIG_MODULES` 时（例如 `tinyconfig`），脚本跳过可加载模块的编译。安装时仅跳过旧版 Kbuild 不支持的模块安装目标，保留新版内核的内置模块元数据安装。

```bash
# 从 kernel.org 编译上游内核
sudo ./scripts/build-kernel.sh upstream latest 8 defconfig

# 仅在 Alinux4 上使用 SRPM
sudo ./scripts/build-kernel.sh srpm 6.6.102-5.2.alnx4.x86_64
```

### 创建第一个内核模块

```bash
MODULE_NAME="hello_module"
mkdir -p $MODULE_NAME && cd $MODULE_NAME

# 创建模块代码
cat > ${MODULE_NAME}.c << 'EOF'
#include <linux/init.h>
#include <linux/module.h>
#include <linux/kernel.h>

MODULE_LICENSE("GPL");
MODULE_AUTHOR("Alinux4 Kernel Dev");
MODULE_DESCRIPTION("Hello World kernel module for alnx4");
MODULE_VERSION("0.1");

static int __init hello_init(void)
{
    printk(KERN_INFO "hello_module: Module loaded (alnx4)\n");
    return 0;
}

static void __exit hello_exit(void)
{
    printk(KERN_INFO "hello_module: Module unloaded\n");
}

module_init(hello_init);
module_exit(hello_exit);
EOF

# 创建 Makefile
cat > Makefile << 'EOF'
obj-m += hello_module.o

KERNEL_DIR := /lib/modules/$(shell uname -r)/build
PWD := $(shell pwd)

all:
	make -C $(KERNEL_DIR) M=$(PWD) modules

clean:
	make -C $(KERNEL_DIR) M=$(PWD) clean

install:
	sudo insmod hello_module.ko

unload:
	sudo rmmod hello_module

.PHONY: all clean install unload
EOF

# 编译和加载
make
sudo make install

# 查看日志
dmesg | tail

# 卸载
sudo make unload
```

---

## Alinux4 手动搭建开发环境

### Step 1: 检测系统架构与信息

在 `kernel-dev` 目录下用 Bash 运行。共享函数只识别 Alinux 系列，请同时核对 `/etc/os-release` 中的版本。未识别到 Alinux 或版本不是 4 时，请勿继续本节的 RPM 安装步骤。

```bash
# 检测架构并设置架构相关变量
ARCH=$(uname -m)
KERNEL_VER=$(uname -r)

echo "系统架构: $ARCH"
echo "内核版本: $KERNEL_VER"
# x86_64 典型输出：6.6.102-5.2.alnx4.x86_64
# aarch64 典型输出：6.6.102-5.2.alnx4.aarch64

# 查看操作系统版本
cat /etc/os-release

source ./scripts/packages.sh
if is_alinux_os_release /etc/os-release; then
    read_alinux_os_name /etc/os-release
else
    echo "No Alinux marker found in /etc/os-release." >&2
fi

# 确认架构支持
case "$ARCH" in
    x86_64)  echo "[✓] x86_64 架构，支持" ;;
    aarch64) echo "[✓] aarch64 架构，支持" ;;
    *)       echo "[✗] 不支持的架构: $ARCH" ; exit 1 ;;
esac
```

### Step 2: 安装内核开发依赖

以下依赖包为 x86_64 和 aarch64 通用，yum 会自动匹配当前架构下载对应包：

```bash
# 通用依赖（两种架构均适用）
sudo yum install -y \
  gcc gcc-c++ make binutils \
  flex bison \
  elfutils-libelf-devel openssl-devel ncurses-devel \
  bc perl python3 python3-devel \
  git dwarves wget curl kmod
```

**依赖包说明：**

| 软件包 | 用途 | 必需 | 架构 |
|--------|------|------|------|
| gcc, gcc-c++ | GNU 编译器 | ✓ | 通用 |
| make | 构建工具 | ✓ | 通用 |
| binutils | 二进制工具 | ✓ | 通用 |
| flex, bison | 词法/语法分析器 | ✓ | 通用 |
| elfutils-libelf-devel | ELF 文件处理 | ✓ | 通用 |
| openssl-devel | SSL/TLS 库 | ✓ | 通用 |
| ncurses-devel | 终端 UI 库 | ✓ | 通用 |
| bc | 任意精度计算器（内核构建 `timeconst.h` 必需） | ✓ | 通用 |
| dwarves (pahole) | DWARF 调试工具 | ✓ | 通用 |
| kmod | 内核模块工具 | ✓ | 通用 |
| git | 版本控制 | ○ | 通用 |
| ccache | 编译加速（Alinux4 仓库未提供，可选） | ○ | 通用 |

> **注意**：yum 仓库的 baseurl 中架构路径不同：
> - x86_64: `https://mirrors.aliyun.com/alinux/4/updates/x86_64/os/`
> - aarch64: `https://mirrors.aliyun.com/alinux/4/updates/aarch64/os/`

**检查依赖是否已安装：**

```bash
echo "当前架构: $(uname -m)"
for pkg in gcc make flex bison elfutils-libelf-devel openssl-devel ncurses-devel bc dwarves perl python3 kmod; do
    if rpm -q $pkg &>/dev/null; then
        echo "[✓] $pkg 已安装"
    else
        echo "[✗] $pkg 未安装"
    fi
done
```

### Step 3: 安装内核 devel 包

```bash
# 获取当前内核版本和架构
KERNEL_VER=$(uname -r)
ARCH=$(uname -m)
echo "当前内核：$KERNEL_VER （架构：$ARCH）"
# x86_64 示例：6.6.102-5.2.alnx4.x86_64
# aarch64 示例：6.6.102-5.2.alnx4.aarch64

# 安装匹配的 devel 包和 headers 包（yum 自动匹配架构）
sudo yum install -y kernel-devel-$KERNEL_VER kernel-headers-$KERNEL_VER

# 验证安装
ls -l /lib/modules/$KERNEL_VER/build
```

**验证成功标志：**
```
# x86_64:
/lib/modules/6.6.102-5.2.alnx4.x86_64/build -> ../../usr/src/kernels/...
# aarch64:
/lib/modules/6.6.102-5.2.alnx4.aarch64/build -> ../../usr/src/kernels/...
```

### Step 4: 验证编译环境

```bash
# 检查 GCC 版本
gcc --version
# setup.sh、check-env.sh 和 verify-env.sh 要求 GCC >= 10.0。
# 已安装新版但检查仍失败时，用 command -v gcc 确认 PATH 中优先使用的编译器。
# 仅在编译 GCC 插件时需要匹配当前 GCC 的插件开发包。verify-env.sh 检查
# $(gcc -print-file-name=plugin)/include 下的 gcc-plugin.h 和 plugin-version.h，
# 缺少时仅警告，不影响普通模块的试编译。

# 检查 Make 版本
make --version

# 检查 kmod 版本
kmod --version

# 检查内核头文件
ls /usr/include/linux/*.h | head -5

# 测试编译简单模块
mkdir -p /tmp/kernel_test && cd /tmp/kernel_test

cat > test_module.c << 'EOF'
#include <linux/init.h>
#include <linux/module.h>
MODULE_LICENSE("GPL");
static int __init test_init(void) { return 0; }
static void __exit test_exit(void) {}
module_init(test_init);
module_exit(test_exit);
EOF

cat > Makefile << 'EOF'
obj-m += test_module.o
KERNEL_DIR := /lib/modules/$(shell uname -r)/build
PWD := $(shell pwd)
all:
	make -C $(KERNEL_DIR) M=$(PWD) modules
clean:
	make -C $(KERNEL_DIR) M=$(PWD) clean
EOF

make && ls -lh test_module.ko
```

---

## 内核 Module 开发

### 创建自定义 Module

以下脚本可创建一个完整的内核模块项目，包含源码和 Makefile：

```bash
#!/bin/bash
# 用法: bash create_module.sh <module_name>
MODULE_NAME="${1:?请提供模块名称}"

if [ -d "$MODULE_NAME" ]; then
    echo "[✗] 目录已存在：$MODULE_NAME"
    exit 1
fi

mkdir -p "$MODULE_NAME" && cd "$MODULE_NAME"

# 创建模块代码
cat > ${MODULE_NAME}.c << CEOF
/* ${MODULE_NAME} - Kernel Module for Alinux4 */
#include <linux/init.h>
#include <linux/module.h>
#include <linux/kernel.h>

MODULE_LICENSE("GPL");
MODULE_AUTHOR("Alinux4 Kernel Dev");
MODULE_DESCRIPTION("${MODULE_NAME}: A simple kernel module for alnx4");
MODULE_VERSION("0.1");

static int __init ${MODULE_NAME}_init(void)
{
    printk(KERN_INFO "${MODULE_NAME}: Module loaded (alnx4)\n");
    printk(KERN_INFO "${MODULE_NAME}: Hello, Alinux4 Kernel!\n");
    return 0;
}

static void __exit ${MODULE_NAME}_exit(void)
{
    printk(KERN_INFO "${MODULE_NAME}: Module unloaded\n");
}

module_init(${MODULE_NAME}_init);
module_exit(${MODULE_NAME}_exit);
CEOF

# 创建 Makefile
cat > Makefile << MEOF
obj-m += ${MODULE_NAME}.o

KERNEL_DIR := /lib/modules/\$(shell uname -r)/build
PWD := \$(shell pwd)

all:
	make -C \$(KERNEL_DIR) M=\$(PWD) modules

clean:
	make -C \$(KERNEL_DIR) M=\$(PWD) clean

install:
	sudo insmod ${MODULE_NAME}.ko

unload:
	sudo rmmod ${MODULE_NAME}

status:
	dmesg | tail -20 | grep ${MODULE_NAME}

.PHONY: all clean install unload status
MEOF

echo "[✓] Module 文件已创建:"
echo "  - ${MODULE_NAME}/${MODULE_NAME}.c"
echo "  - ${MODULE_NAME}/Makefile"
echo ""
echo "快速开始:"
echo "  cd ${MODULE_NAME} && make && sudo make install"
```

### 编译和测试 Module

```bash
cd my_module

# 编译
make

# 查看生成的文件
ls -lh *.ko

# 显示模块信息
modinfo my_module.ko

# 加载模块（需要 root）
sudo insmod my_module.ko

# 检查是否加载成功
lsmod | grep my_module

# 查看内核日志
dmesg | tail -10

# 卸载模块
sudo rmmod my_module

# 再次查看日志
dmesg | tail -10
```

---

## 故障排查

### 自动化诊断工具

**使用环境检查脚本：**

```bash
# 检查所有依赖
./scripts/check-env.sh

# 自动安装缺失的依赖
sudo ./scripts/install-deps.sh

# 仅在 Alinux4 上一键搭建环境
sudo ./scripts/setup.sh
```

`setup.sh`、`check-env.sh`、`install-deps.sh`、`verify-env.sh` 与 `build-kernel.sh` 在使用 `uname -r` 拼软件包名、`/boot/config-<release>` 和 `/lib/modules/<release>/build` 之前，会拒绝空值、`.`、`..`、以 `-` 开头，或含 `/`、空白、换行及其他 `[A-Za-z0-9._+-]` 之外字符的内核版本。校验规则集中在 `scripts/packages.sh` 的 `is_valid_kernel_ver` / `require_kernel_release`，由各脚本共用。`uname -r` 或 `uname -m` 探测本身失败（命令返回非零）时，`setup.sh` 会在安装软件包前报错并以状态 1 退出（`failed to detect running kernel version (uname -r failed).` / `failed to detect machine architecture (uname -m failed).`），不再把失败的探测当作有效版本继续执行；内核版本本身仍交由 `is_valid_kernel_ver` 校验，与 `install-deps.sh` 的探测方式一致。

### Alinux4 常见问题

**Q1: 缺少内核头文件**

```bash
# 检查 devel 包
rpm -qa | grep kernel-devel

# 安装匹配的 devel 包
sudo yum install kernel-devel-$(uname -r) kernel-headers-$(uname -r)

# 验证链接
ls -l /lib/modules/$(uname -r)/build
```

**Q2: GCC 版本不匹配**

```bash
# 查看 GCC 版本
gcc --version

# 重新安装 GCC
sudo yum reinstall gcc gcc-c++
```

**Q3: 编译时内存不足**

```bash
# 减少编译线程数
make -j2

# 或增加 swap
sudo fallocate -l 4G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
```

**Q4: insmod 失败 - 无效格式**

```bash
# 检查内核版本匹配
uname -r
modinfo my_module.ko | grep vermagic

# 如果不匹配，重新编译
make clean && make
```

**Q5: Secure Boot 阻止模块加载**

```bash
# 临时禁用 Secure Boot（重启时按 F2/Del 进入 BIOS）
# 或为模块签名
sudo mokutil --disable-validation
```

**Q6: 缺少 kmod 工具**

```bash
# 安装 kmod
sudo yum install kmod

# 验证
kmod --version
```

**Q7: 编译警告 "compiler differs from the one used to build the kernel"**

这是正常警告，表示当前 GCC 版本与编译内核时的 GCC 版本略有不同。
只要主版本相同（如都是 GCC 12.3），通常可以安全忽略。

```bash
# 查看内核编译版本
cat /proc/version

# 查看当前 GCC 版本
gcc --version
```

**Q8: BTF generation skipped**

```bash
# 警告信息：Skipping BTF generation due to unavailability of vmlinux
# 这是正常现象，BTF 是可选功能，不影响模块基本功能
# 如需 BTF 支持，需要编译完整的内核
```

### Alinux4 诊断命令

```bash
# 检查已安装的依赖
rpm -qa | grep -E 'gcc|make|flex|bison|kmod'

# 检查内核头文件
ls /usr/include/linux/*.h | wc -l

# 检查 Kbuild 系统
ls -l /lib/modules/$(uname -r)/build/Makefile

# 查看模块依赖
modinfo my_module.ko

# 查看内核日志
dmesg | tail -50

# 检查内核版本
cat /etc/system-release
uname -r
```

---

## 验收标准

### 环境搭建验收

| 步骤 | 检查命令 | 成功标志 |
|------|---------|---------|
| 1️⃣ 依赖安装 | `gcc --version` | GCC >= 10.0 |
| 2️⃣ 工具链 | `make --version` | Make >= 4.0 |
| 3️⃣ kmod 工具 | `kmod --version` | kmod 已安装 |
| 4️⃣ 内核头文件 | `ls /usr/include/linux` | 头文件存在 |
| 5️⃣ Kbuild | `ls /lib/modules/$(uname -r)/build` | build 链接存在 |
| 6️⃣ 编译测试 | `make` (测试模块) | .ko 文件生成 |
| 7️⃣ 加载测试 | `sudo insmod test.ko` | 无报错，dmesg 有输出 |

### Module 开发验收

```bash
# 1. 创建 module（使用上面的 create_module.sh 脚本）
bash create_module.sh test_mod

# 2. 编译 module
cd test_mod && make

# 3. 生成 .ko 文件
ls -lh test_mod.ko  # 应该有文件

# 4. 加载 module
sudo insmod test_mod.ko  # 无报错

# 5. 查看日志
dmesg | tail  # 应有 "test_mod: Module loaded"

# 6. 卸载 module
sudo rmmod test_mod  # 无报错
```

---

## 最佳实践

### 1. 在 Alinux4 上使用 ccache 加速编译

```bash
# Alinux4 仓库未提供 ccache；如已自行安装，可继续配置

# 配置缓存目录并在 make 命令行传入 CC（Kbuild 会覆盖环境变量 CC）
export CCACHE_DIR=$HOME/.ccache
make CC="ccache gcc" -j"$(nproc)"

# 查看统计
ccache --stats
```

**编译速度提升：**
- 首次编译：~45 分钟
- 二次编译：~8 分钟（提升 5.6 倍）

### 2. 保存内核配置

```bash
# 备份当前配置
cp /boot/config-$(uname -r) ~/kernel-configs/my-config

# 恢复配置（用于上游内核源码树时先清空不存在的发行版证书路径）
cp ~/kernel-configs/my-config /usr/src/kernels/linux-*/.config
scripts/config --set-str SYSTEM_TRUSTED_KEYS ""
scripts/config --set-str SYSTEM_REVOCATION_KEYS ""
make olddefconfig
```

### 3. 增量编译

```bash
# 只编译修改的部分
make -j8 && make modules -j8

# 清理特定模块
make M=drivers/net clean && make M=drivers/net
```

### 4. 版本控制

```bash
cd my_module
git init
git add .
git commit -m "Initial kernel module"
```

---

## Examples

- [编译新内核](examples/build-kernel.md) — **双方法编译指南**（SRPM/Upstream），包含配置优化、编译加速、安装流程
- [编译示例内核 Module](examples/build-module.md) — Hello World 内核模块的创建、编译、加载、卸载
- [示例模块集合](examples/README.md) — 包含 hello_module、param_module、proc_module、char_device；proc_module 按内核版本兼容 Linux < 5.6 与 >= 5.6 的 proc_create 接口；char_device 的 write 会替换消息并把读位置重置到开头，随后 read 返回新消息，并按内核版本兼容 Linux < 6.4 与 >= 6.4 的 class_create 接口

---

## Scripts

| 脚本 | 描述 |
|------|------|
| `scripts/build-kernel.sh` | **内核编译自动化**（支持 SRPM/Upstream 双方法） |
| `scripts/check-env.sh` | 检查环境依赖 |
| `scripts/install-deps.sh` | 自动安装依赖 |
| `scripts/setup.sh` | 在 Alinux4 上一键搭建开发环境 |
| `scripts/verify-env.sh` | 全面验证环境（含测试编译，支持 Alinux4/Debian/Ubuntu） |
| `scripts/test-module.sh` | 自动化测试内核模块（按示例 `DEVICE_NAME`/`PROC_NAME` 解析 `/dev`、`/proc` 条目，缺失时失败） |

**build-kernel.sh 用法：**
```bash
# Upstream 方法（推荐，快速）
./scripts/build-kernel.sh upstream latest 8 defconfig

# SRPM 方法（Alinux4 官方）
./scripts/build-kernel.sh srpm $(uname -r)

# 查看编译状态
./scripts/build-kernel.sh status

# 安装编译好的内核
./scripts/build-kernel.sh install upstream
```

---

## Documentation

| 文档 | 描述 |
|------|------|
| [docs/troubleshooting.md](docs/troubleshooting.md) | **内核编译故障排查指南**（10+ 常见问题及解决方案） |
| [docs/module-signing.md](docs/module-signing.md) | 内核模块签名指南（Secure Boot） |
| [docs/build-performance.md](docs/build-performance.md) | 编译性能优化指南（ccache、并行编译） |

---

## References

- [Alinux4 软件仓库](references/alinux4-repo.md) — 仓库地址、YUM 配置、常用内核包
- [内核开发资源](references/kernel-resources.md) — 内核源码、官方文档、驱动开发指南等
- [参考文档校验](references/docs-validation.md) — `scripts/validate-docs.py` 的检查项与符号链接/目录联接拒绝规则

---

**适用系统**: Alinux4 (alnx4)。Debian 和 Ubuntu 可使用依赖检查、安装和上游内核编译准备功能。
**支持架构**: x86_64, aarch64
**支持内核**:
  - Alinux4 官方内核（通过 SRPM 编译，如 6.6.102-5.2.alnx4）
  - 上游最新内核（通过 kernel.org，如 6.12.x、6.13.x）
**dist 字段**: alnx4
**软件仓库 (x86_64)**: https://mirrors.aliyun.com/alinux/4/updates/x86_64/os/Packages/
**软件仓库 (aarch64)**: https://mirrors.aliyun.com/alinux/4/updates/aarch64/os/Packages/
**源码包 (SRPM)**: https://mirrors.aliyun.com/alinux/4/updates/source/Packages/
**最后更新**: 2026-03-17
