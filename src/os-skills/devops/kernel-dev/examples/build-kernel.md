# Example: 编译新内核

适用于 Alinux4 (alnx4)，支持 x86_64 和 aarch64 双架构。

## 快速开始（推荐）

使用自动化脚本一键编译内核：

```bash
# 方式 1: 编译最新上游内核（推荐，约 30-60 分钟）
cd /usr/share/anolisa/skills/kernel-dev
sudo ./scripts/build-kernel.sh upstream latest 8 defconfig

# 方式 2: 编译 Alinux4 官方内核（约 1-3 小时，自动匹配当前内核版本）
sudo ./scripts/build-kernel.sh srpm $(uname -r)

# 或指定特定版本
sudo ./scripts/build-kernel.sh srpm 6.6.102-5.2.alnx4.x86_64

# 查看编译状态
./scripts/build-kernel.sh status

# 安装编译好的内核
sudo ./scripts/build-kernel.sh install upstream
```

使用 `current` 时，脚本会将当前内核的启动配置复制到 Kbuild 将读取的位置，
再执行 `olddefconfig`。默认写入源码目录的 `.config`。如需分离输出目录，
可在干净的源码树上使用以下命令。请先备份目标配置，已有文件将被替换。

```bash
sudo KBUILD_OUTPUT=/root/kernel-out KCONFIG_CONFIG=board.config \
    ./scripts/build-kernel.sh upstream 6.12.9 4 current
```

此例写入 `/root/kernel-out/board.config`。相对的 `KBUILD_OUTPUT` 从内核源码目录
起算，绝对的 `KCONFIG_CONFIG` 则直接使用。后续调用 `make` 或 `./scripts/build-kernel.sh install upstream` 时保持这两个变量一致（安装脚本会在 `make` 命令行显式传入 `O=` 和 `KCONFIG_CONFIG=`，不受 `sudo` 默认 `env_reset` 影响）。

> 注意：运行 `build-kernel.sh srpm` 或 `build-kernel.sh upstream` 时，并行编译任务数参数 `jobs`（第 3 个参数，默认 `$(nproc)`）必须为正整数（如 `4`、`8`），否则脚本会在安装依赖前直接拒绝执行；`menuconfig` 要求标准输入与标准输出均为交互式终端（TTY），会直接连接终端运行而不经过 `tee` 管道（非交互环境请使用 `defconfig`、`tinyconfig` 或 `current`）；缺少或无 `ID=` 的 `/etc/os-release` 会安全回退为 `unknown`（可通过 `OS_RELEASE_FILE` 覆盖路径）。

---

## 两种编译方法对比

| 特性 | SRPM 方法 | Upstream 方法 |
|------|-----------|---------------|
| **来源** | Alinux4 官方仓库 | kernel.org |
| **版本** | Alinux4 官方版本（如 6.6.102-5.2.alnx4） | 上游最新版本（如 6.12.x、6.13.x） |
| **配置** | Alinux4 定制配置 | 通用 defconfig |
| **输出** | RPM 包（易安装） | bzImage + modules |
| **编译时间** | 1-3 小时 | 30-60 分钟 |
| **适用场景** | 生产环境、系统兼容 | 新特性测试、学习 |
| **难度** | 中等 | 简单 |

---

## 架构差异说明

| 项目 | x86_64 | aarch64 |
|------|--------|--------|
| 内核镜像目标 | `bzImage` | `Image` |
| 镜像路径 | `arch/x86/boot/bzImage` | `arch/arm64/boot/Image` |
| 仓库路径 | `.../x86_64/os/Packages/` | `.../aarch64/os/Packages/` |
| ARCH 变量 | `x86_64` | `arm64` |

---

## 方法一：Upstream 方法（推荐）

### 1. 准备环境

```bash
# 安装依赖
sudo yum install -y \
  gcc gcc-c++ make binutils \
  flex bison \
  elfutils-libelf-devel openssl-devel ncurses-devel \
  bc dwarves perl python3 python3-devel \
  git wget curl kmod \
  rpm-build rpmdevtools

# 创建编译目录
mkdir -p /root/upstream-kernel
cd /root/upstream-kernel
```

### 2. 下载内核源码

```bash
# 获取最新稳定版本
KERNEL_VER=$(curl -sL https://kernel.org/ | grep -o 'linux-[0-9.]*\.tar\.xz' | head -1 | sed 's/linux-//;s/\.tar\.xz//')
echo "Latest kernel: $KERNEL_VER"

# 下载源码（按主版本号推导目录；主线 -rc 版本从 git.kernel.org/torvalds/t/ 下载 .tar.gz）
MAJOR_VER="${KERNEL_VER%%.*}"
wget "https://cdn.kernel.org/pub/linux/kernel/v${MAJOR_VER}.x/linux-${KERNEL_VER}.tar.xz"
tar -xf "linux-${KERNEL_VER}.tar.xz"
cd "linux-${KERNEL_VER}"

# 如需测试主线候选版本（例如 6.13-rc1），可使用脚本或手动下载 .tar.gz 快照：
# sudo ./scripts/build-kernel.sh upstream 6.13-rc1 8 defconfig
# wget https://git.kernel.org/torvalds/t/linux-6.13-rc1.tar.gz && tar -xf linux-6.13-rc1.tar.gz
```

### 3. 配置内核

```bash
# 检测架构
ARCH=$(uname -m)
echo "Architecture: $ARCH"

# 方式 1: 使用当前内核配置（推荐，保留硬件优化）
cp /boot/config-$(uname -r) .config
# 清空上游源码树中不存在的发行版证书路径，避免 certs/x509_* 编译失败
scripts/config --set-str SYSTEM_TRUSTED_KEYS ""
scripts/config --set-str SYSTEM_REVOCATION_KEYS ""
make olddefconfig

# 方式 2: 使用默认配置
make defconfig

# 方式 3: 最小化配置（适合容器/嵌入式）
make tinyconfig

# 方式 4: 交互式配置（需要交互式 TTY，勿将 stdout 管道到 tee）
make menuconfig

# 方式 5: 服务器优化配置
make defconfig
if [ "$ARCH" = "x86_64" ]; then
    scripts/config --enable HUGETLBFS
    scripts/config --enable NUMA
    scripts/config --disable CFG80211  # 禁用无线
    scripts/config --disable BT        # 禁用蓝牙
else
    scripts/config --enable HUGETLBFS
    scripts/config --enable NUMA
    scripts/config --enable ARM_SMMU_V3
    scripts/config --disable CFG80211
    scripts/config --disable BT
fi
make olddefconfig
```

### 4. 编译内核

```bash
# 设置编译参数
ARCH=$(uname -m)
JOBS=$(nproc)  # 使用所有 CPU 核心

# 启用 ccache 加速（Kbuild 顶层 Makefile 会覆盖环境变量 CC，需在 make 命令行传入）
MAKE_CC_ARGS=()
if command -v ccache &>/dev/null; then
    MAKE_CC_ARGS=("CC=ccache ${CROSS_COMPILE:-}gcc")
    echo "Ccache enabled (${MAKE_CC_ARGS[0]})"
fi

# 根据架构设置编译目标
if [ "$ARCH" = "x86_64" ]; then
    IMAGE_TARGET="bzImage"
else
    IMAGE_TARGET="Image"
fi

# 开始编译（后台运行，日志保存到 /tmp/upstream-kernel-build.log）
make "${MAKE_CC_ARGS[@]}" -j"$JOBS" "$IMAGE_TARGET" 2>&1 | tee /tmp/upstream-kernel-build.log &
echo "Build started, monitor: tail -f /tmp/upstream-kernel-build.log"

# 或前台编译（可见实时进度）
make "${MAKE_CC_ARGS[@]}" -j"$JOBS" "$IMAGE_TARGET"
```

### 5. 编译模块

```bash
# tinyconfig 等配置可能关闭可加载模块
if grep -Fxq '# CONFIG_MODULES is not set' .config; then
    echo "未启用可加载模块，跳过模块编译"
else
    make "${MAKE_CC_ARGS[@]}" -j"$JOBS" modules 2>&1 | tee -a /tmp/upstream-kernel-build.log
fi
```

**编译产物：**

| 架构 | 内核镜像 | 启用可加载模块时的构建清单 |
|------|---------|----------|
| x86_64 | `arch/x86/boot/bzImage` | `modules.order` |
| aarch64 | `arch/arm64/boot/Image` | `modules.order` |

---

## 方法二：SRPM 方法（Alinux4 官方）

### 1. 准备环境

```bash
# 安装依赖和 RPM 构建工具
sudo yum install -y \
  gcc gcc-c++ make binutils \
  flex bison elfutils-libelf-devel openssl-devel ncurses-devel \
  bc dwarves perl python3 git \
  rpm-build rpmdevtools yum-utils

# 创建 RPM 构建目录
mkdir -p /root/rpmbuild/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS}
cd /root/rpmbuild
```

### 2. 下载 SRPM

```bash
# 指定版本和发行号。源码包名不含运行内核的 .x86_64 或 .aarch64 后缀。
cd /root/rpmbuild/SRPMS
release=6.6.102-5.2.alnx4
```

在同一终端选择一种下载方式。已配置源码仓库时，使用 `yumdownloader`。

```bash
yumdownloader --source "kernel-$release" --releasever=4
```

未配置源码仓库时，可用 `wget` 直接下载。
x86_64 和 aarch64 共用[源码包目录](https://mirrors.aliyun.com/alinux/4/updates/source/Packages/)。
若已有同名文件，`--no-clobber` 会跳过下载，请先确认该文件完整且来源可信。

```bash
wget --no-clobber "https://mirrors.aliyun.com/alinux/4/updates/source/Packages/kernel-${release}.src.rpm"
```

### 3. 安装 SRPM

```bash
# 只解开上一步选定的源码包。校验或解包失败时停止，避免使用旧的 kernel.spec。
srpm="kernel-$release.src.rpm"
rpm -qp --queryformat '%{NAME}-%{VERSION}-%{RELEASE}:%{SOURCEPACKAGE}\n' "$srpm"
# 确认输出为 kernel-$release:1（本例为 kernel-6.6.102-5.2.alnx4:1）后再执行安装
rpm -ivh --define "_topdir /root/rpmbuild" \
  --define "_specdir /root/rpmbuild/SPECS" "$srpm"

# 验证文件
ls -l /root/rpmbuild/SPECS/kernel.spec
ls -l /root/rpmbuild/SOURCES/
```

### 4. 准备编译

```bash
cd /root/rpmbuild/SPECS

# 准备构建环境（下载补丁、解压源码）
rpmbuild -bp kernel.spec --define "_topdir /root/rpmbuild"
```

### 5. 编译内核

```bash
# 编译内核（不包含 debug 和文档，减少编译时间）
rpmbuild -bc kernel.spec \
    --define "_topdir /root/rpmbuild" \
    --define "with_debug 0" \
    --define "with_doc 0" \
    --define "with_headers 1" \
    --define "with_perf 1" \
    2>&1 | tee /tmp/kernel-rpmbuild.log &

echo "Build started, monitor: tail -f /tmp/kernel-rpmbuild.log"
```

### 6. 获取 RPM 包

```bash
# 编译完成后，RPM 包位置
ls -lh /root/rpmbuild/RPMS/x86_64/kernel-*.rpm
```

---

## 安装内核

> 注意：执行 `./scripts/build-kernel.sh install <srpm|upstream> [version]` 时，未知安装方式、缺少匹配的 `kernel-*.rpm` 包、缺少 `linux-<version>` 源码目录或未找到 GRUB 更新命令（`grub2-mkconfig` / `update-grub` / `grub-mkconfig`）都会直接报错并退出。脚本会按发行版自动调用对应的 GRUB 更新命令，并支持通过 `OUTPUT_DIR`、`WORK_DIR`、`LOG_FILE` 覆盖默认路径；安装上游内核时若设置了 `KBUILD_OUTPUT` 或 `KCONFIG_CONFIG`，脚本会在 `make` 命令行显式传递 `O=` 和 `KCONFIG_CONFIG=`，避免 `sudo` 默认 `env_reset` 清除它们。

### 方式 A: 安装 Upstream 内核

```bash
cd /root/upstream-kernel/linux-*

# Linux 6.1 等旧版在关闭模块时拒绝 modules_install。新版仍需安装 modules.builtin*。
if grep -Fxq '# CONFIG_MODULES is not set' .config &&
   grep -Eq '^modules[[:space:]]+modules_install:[[:space:]]*$' Makefile; then
    echo "跳过不支持的模块安装目标"
else
    sudo make modules_install
fi

# 安装内核
sudo make install

# 更新 GRUB（Alinux4/RPM 使用 grub2-mkconfig，Debian/Ubuntu 使用 update-grub 或 grub-mkconfig）
sudo grub2-mkconfig -o /boot/grub2/grub.cfg   # Alinux4 / RPM
# sudo update-grub                             # Debian / Ubuntu

# 重启
sudo reboot
```

### 方式 B: 安装 SRPM 编译的 RPM

```bash
# 安装所有内核 RPM 包
sudo rpm -ivh /root/rpmbuild/RPMS/x86_64/kernel-*.rpm

# 更新 GRUB2
sudo grub2-mkconfig -o /boot/grub2/grub.cfg

# 重启
sudo reboot
```

---

## 验证新内核

```bash
# 重启后检查内核版本
uname -r
uname -a

# 查看启动的内核镜像
cat /proc/version

# 检查内核模块加载
lsmod | head -10

# 查看内核日志
dmesg | tail -20
```

---

## 编译优化技巧

### 1. 使用 Ccache 加速

> 注意：ccache 为可选工具，Alinux4 仓库不提供 `ccache` 包（仅有 `ccache-swig`，安装的是 `/usr/bin/ccache-swig`，而非 `/usr/bin/ccache`）；仅在已单独安装 ccache 时使用以下配置。

```bash
# 配置缓存目录并在 make 命令行传入 CC（Kbuild 会覆盖环境变量 CC）
export CCACHE_DIR=$HOME/.ccache
make CC="ccache gcc" -j"$(nproc)"

# 查看统计
ccache --stats
ccache --zero-stats  # 清零统计
```

**性能提升：**
- 首次编译：~45 分钟
- 二次编译：~8 分钟（提升 **5.6 倍**）

### 2. 并行编译

```bash
# 根据 CPU 核心数设置
JOBS=$(nproc)
make -j$JOBS

# 或手动指定（建议核心数 +1）
make -j8
```

### 3. 增量编译

```bash
# 只编译修改的部分
make -j8  # 默认目标会在启用 CONFIG_MODULES 时一并编译模块

# 清理特定目录后重新编译
make M=drivers/net clean && make M=drivers/net -j8
```

### 4. 内存优化

```bash
# 如果内存不足（<4GB），减少线程数
make -j2

# 或增加 swap
sudo fallocate -l 4G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
```

---

## 故障排查

### 编译失败常见原因

```bash
# 1. 缺少依赖
sudo yum install gcc make flex bison elfutils-libelf-devel ncurses-devel bc

# 2. 内存不足
free -h
# 如果可用内存<2GB，减少编译线程：make -j2

# 3. 磁盘空间不足
df -h /root
# 确保有至少 20GB 可用空间

# 4. 查看编译错误
tail -100 /tmp/upstream-kernel-build.log
```

### 配置问题

```bash
# 重新生成配置（Kbuild 会调用 scripts/kconfig/conf 处理 Kconfig）
make olddefconfig

# 检查配置冲突：重新运行并查看告警
make olddefconfig 2>&1 | grep -iE 'warning|error' || true
```

---

## 参考资源

- [kernel.org](https://kernel.org) - 最新内核下载
- [Alinux4 仓库](https://mirrors.aliyun.com/alinux/4/) - Alinux4 官方软件包
- [内核编译指南](https://www.kernel.org/doc/html/latest/admin-guide/README.html) - 官方文档
