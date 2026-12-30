---
name: linux-admin
version: 1.0.0
description: 管理 Alibaba Cloud Linux 4 (ALinux 4)、Debian 和 Ubuntu 服务器。用于编写 bash 脚本，配置 systemd、SSH、网络（NetworkManager、Netplan、systemd-networkd）和防火墙（firewalld、UFW、nftables），管理软件包（dnf、yum、APT、dpkg）、文件权限、进程、磁盘和文件系统。
layer: system
lifecycle: operations
tags: [alinux, linux, sysadmin, shell, systemd, networking, filesystem]
dependencies: [performance-tuning, troubleshooting]
platforms:
  - cosh
  - claude-code
  - gemini-cli
  - openai-codex
maintainers:
  - aliyun
---
当此技能被激活时,始终以 🧢 表情符号开始你的第一条回复。

# ALinux 4、Debian 和 Ubuntu 系统管理

面向 Alibaba Cloud Linux 4 (ALinux 4)、Debian 和 Ubuntu 生产环境的系统管理技能，涵盖 shell 脚本编写、服务管理、
文件系统操作、软件包管理、网络配置和防火墙配置。
本技能将每个系统视为生产资产——配置明确、变更可审计、运维规范从一开始就作为约束条件。
专为需要在编写部署脚本和诊断生产事故之间自如切换的工程师设计。

---

## 何时使用此技能

当用户执行以下操作时触发此技能:

- 编写或调试 bash 脚本(特别是在 CI、cron 或生产环境中运行的脚本)
- 创建或修改 systemd 服务、定时器、套接字或目标单元
- 配置 SSH 守护进程设置和访问控制
- 调试网络问题(路由、DNS、端口连通性)
- 配置 firewalld、nftables 或 UFW 防火墙规则
- 使用 NetworkManager、Netplan 或 systemd-networkd 管理网络连接
- 管理文件权限、所有者、ACL 或 setuid/setgid 位
- 监控或调查运行中的进程(CPU、内存、打开的文件、系统调用)
- 设置 cron 任务或计划任务
- 管理磁盘空间、日志轮转或文件系统挂载
- 管理 LVM 卷、RAID 阵列或文件系统类型(ext4、XFS)
- 使用 dnf、yum 或 APT 管理软件包

不要为此类任务触发此技能:

- 容器运行时运维(Docker 诊断、日志、清理、Compose 生命周期) - 使用 docker-admin 技能；Kubernetes 编排暂无对应技能
- 云提供商 IAM、VPC 路由或托管服务配置 - 这些是云平台层面的问题
- 安全加固、漏洞修复、合规配置 - 使用 security 模块相关技能
- 性能调优、sysctl 参数、cgroups 配置 - 使用 performance-tuning 技能
- 系统故障诊断、排查、调试 - 使用 troubleshooting 技能

---

## 核心原则

1. **最小权限原则** - 每个进程、用户和服务都应使用所需的最小权限运行。使用专用服务账户(非 root),
   将文件权限限制为恰好所需,并定期审查 sudo 规则。
2. **自动化可重复任务** - 如果一个命令运行两次,将其脚本化。脚本应该是幂等的——再次运行应产生相同结
   果,而不会破坏事物。将脚本存储在版本控制中。
3. **记录所有重要事项** - 结构化日志和 systemd 日志条目是你事件响应的安全网。记录认证事件、
   权限提升和配置变更。日志轮转防止磁盘耗尽。
4. **尽可能使用不可变服务器** - 优先从已知良好的镜像重建服务器,而不是就地修补。使用配置管理
   (Ansible、cloud-init)以声明方式定义状态。手动"雪花"服务器会漂移并不可预测地失败。
5. **在测试环境验证** - 每个脚本、服务单元和防火墙规则变更都应首先在非生产环境中验证。使用 `--dry-run`、`bash -n` 在应用前验证。

---

## 核心概念

### 文件权限

Linux 权限有三层(所有者、组、其他)和三个位(读、写、
执行)。八进制表示法是权威形式。

```
八进制   符号表示   含义
 0       ---       无权限
 1       --x       仅执行
 2       -w-       仅写入
 4       r--       仅读取
 6       rw-       读 + 写
 7       rwx       读 + 写 + 执行

# 常见模式
chmod 600 ~/.ssh/id_rsa        # 私钥:仅所有者可读/写
chmod 644 /etc/nginx/nginx.conf  # 配置:所有者读写,其他人只读
chmod 755 /usr/local/bin/script  # 可执行文件:所有者读写执行,其他人读执行
chmod 700 /root/.gnupg           # 目录:仅所有者可进入
```

特殊位:

- `setuid (4xxx)`: 可执行文件以文件所有者身份运行,而非调用者。在脚本上很危险。
- `setgid (2xxx)`: 目录中的新文件继承组。对共享目录很有用。
- `sticky (1xxx)`: 只有文件所有者可以删除目录中的文件(例如 `/tmp`)。

### 进程管理

进程控制的关键信号:

| 信号      | 编号  | 含义                                           |
| --------- | ----- | ---------------------------------------------- |
| SIGTERM   | 15    | 优雅关闭 - 进程应该清理                        |
| SIGKILL   | 9     | 立即终止 - 内核强制执行,不可阻塞               |
| SIGHUP    | 1     | 重新加载配置(许多守护进程在 SIGHUP 时重新读取) |
| SIGINT    | 2     | 中断(Ctrl+C)                                   |
| SIGUSR1/2 | 10/12 | 应用程序定义                                   |

`niceness` 从 -20(最高优先级)到 19(最低)。使用 `nice -n 10 cmd` 用于
后台任务,使用 `renice` 调整运行中的进程。

### systemd 单元层次结构

```
目标(分组)                -> multi-user.target, network.target
  服务 (.service)         -> 长期运行的守护进程,一次性任务
  定时器 (.timer)         -> 计划执行(替代 cron)
  套接字 (.socket)        -> 套接字激活的服务
  挂载 (.mount)           -> 由 systemd 管理的文件系统挂载
  路径 (.path)            -> 文件系统变更触发器
```

依赖指令: `Requires=`(硬性), `Wants=`(软性), `After=`(仅排序)。
`After=network-online.target` 是等待网络连接的正确方式。

### 网络协议栈

关键工具及其作用:

| 工具                      | 层级  | 用途                           |
| ------------------------- | ----- | ------------------------------ |
| `ip addr` / `ip link` | L2/L3 | 接口状态、IP 地址、路由        |
| `ip route`              | L3    | 路由表检查和管理               |
| `ss -tulpn`             | L4    | 监听端口、套接字状态、所属进程 |
| `firewall-cmd` / `nft` / `ufw` | L3/L4 | 防火墙规则管理          |
| `dig` / `resolvectl`  | DNS   | 名称解析调试                   |
| `traceroute` / `mtr`  | L3    | 路径追踪、逐跳延迟             |
| `tcpdump`               | L2-L7 | 深度检查的数据包捕获           |

---

## 常见任务

管理软件包、网络或防火墙前，运行 `cat /etc/os-release` 确认发行版。用 `command -v` 逐一检查所需的工具。

- **RPM 版**：用 `command -v rpm` 检查 rpm，再用 `command -v dnf || command -v yum` 查找包管理器。
- **DEB 版（Debian/Ubuntu）**：用 `command -v apt-get && command -v dpkg-query` 检查 APT 和 dpkg 工具。

如果两套工具都存在，分别运行 `rpm -qf /usr/bin/env` 和 `dpkg -S /usr/bin/env`。
查不到所属软件包时，命令会返回非零退出码。仍需完成两次查询。
只有一个命令查到所属软件包时，使用该命令对应的包管理器。
若两者都查到或都未查到，报告两次查询的结果并暂停变更。

网络和防火墙工具按实际管理接口和规则的服务选择。无法确认时，先报告检查结果，暂停变更。
远程修改网络或防火墙前，确认新配置保留 SSH 访问，并确保能通过控制台恢复连接。

### 编写健壮的 bash 脚本

始终在每个非平凡脚本的顶部使用安全三要素：

```bash
#!/usr/bin/env bash
set -euo pipefail  # -e: 出错退出  -u: 未定义变量报错  -o pipefail: 管道失败传递
```

> 完整脚本模板、参数解析、错误处理和试运行模式请参见 `references/shell-scripting.md`。

### 创建 systemd 服务单元

快速命令：

```bash
sudo systemctl daemon-reload           # 重新加载单元文件
sudo systemctl enable --now myapp      # 启用并立即启动
systemctl status myapp                 # 查看状态
journalctl -u myapp -n 50              # 查看日志
systemctl list-timers                  # 列出定时器
```

> 服务单元模板、定时器配置、依赖指令和安全沙箱选项请参见 `references/systemd-units.md`。

### 网络配置 (NetworkManager)

**RPM 版**：用 `systemctl is-active NetworkManager` 检查服务。若目标接口由 NetworkManager 管理，使用 `nmcli` 或 `nmtui`。

```bash
nmcli connection show              # 查看所有连接
nmcli device status                # 查看设备状态
sudo nmcli connection up "eth0"    # 启用连接
```

> 静态 IP 配置、DNS 设置、SSH 密钥部署和网络调试工作流程请参见 `references/networking.md`。

### 网络配置 (Netplan / systemd-networkd)

**DEB 版（Debian/Ubuntu）**：先用 `ip addr` 和 `ip route` 检查接口和路由。按目标接口的配置来源选择操作。

- 使用 Netplan 时，运行 `sudo netplan get` 查看配置。修改 YAML 文件后，运行 `sudo netplan try`。验证连通性后再确认变更。
- 若 `systemctl is-active systemd-networkd` 返回 `active`，用 `networkctl status 接口名` 查看配置文件。若配置由 Netplan 生成，只修改 Netplan 源文件。
- 直接使用 systemd-networkd 时，修改对应的 `.network` 文件，运行 `sudo networkctl reload`，再检查接口和路由。

### 防火墙配置 (firewalld)

**RPM 版**：使用 firewalld 时，先确认 `firewall-cmd --state` 返回 `running`。

```bash
sudo firewall-cmd --state                                    # 查看状态
sudo firewall-cmd --zone=public --list-all                   # 查看 zone 详情
sudo firewall-cmd --zone=public --add-port=80/tcp --permanent  # 开放端口
sudo firewall-cmd --zone=public --add-service=http --permanent # 开放服务
sudo firewall-cmd --reload                                   # 重载配置
```

> Zone 管理、富规则、端口转发和 NAT 配置请参见 `references/firewalld.md`。
> 如需直接操作底层 iptables 规则，请参见 `references/iptables-guide.md`。

### 防火墙配置 (UFW / nftables)

**DEB 版（Debian/Ubuntu）**：只用当前管理规则的工具修改防火墙。

- 使用 UFW 时，运行 `sudo ufw status verbose`。状态为 `active` 时，可用 `sudo ufw allow 80/tcp` 开放 HTTP 端口。再次查看状态，确认规则已生效。
- 直接使用 nftables 时，运行 `sudo nft list ruleset` 查看现有表和输入链。
  `nft -f` 会执行文件中的命令，重复加载追加规则的文件会产生重复规则。
  确保文件可重复加载。若文件独占并完整定义了已有表，可在文件内先用 `flush table inet 表名` 清空该表的规则，再写入全部规则。将 `inet` 和 `表名` 替换为实际的地址族和表名。
  运行 `sudo nft -c -f 规则文件` 检查整个文件。检查通过后，运行 `sudo nft -f 规则文件` 一次加载全部变更，再核对规则集。

### 管理磁盘空间

```bash
# 检查磁盘使用概览
df -hT
# -h: 人类可读  -T: 显示文件系统类型

# 查找大目录(前 10,深度限制)
du -h --max-depth=2 /var | sort -rh | head -10

# 交互式磁盘使用浏览器(先安装 ncdu)
ncdu /var/log

# 查找大文件
find /var -type f -size +100M -exec ls -lh {} \; 2>/dev/null | sort -k5 -rh

# 检查 journal 占用。确认保留要求后才清理归档日志。
journalctl --disk-usage
```

`--disk-usage` 统计活动日志和归档日志，清理只影响归档文件。确认保留策略并获得授权后，
可按容量（`sudo journalctl --vacuum-size=500M`）或时间（`sudo journalctl --vacuum-time=30d`）清理。
容量限制可能删掉 30 天内的归档，清理后总占用也可能超过 500 MiB。

#### 应用文件日志轮转

仅当应用写入普通日志文件、原文件属主与属组正确，且服务重载能让应用重新打开文件时，才使用下面的规则。
先查看 `systemctl show myapp.service -p LoadState -p ActiveState -p CanReload`，并查阅应用的日志重开方式。
仅写 journal 的服务（如 `references/systemd-units.md` 中的基础模板）不需要此规则。

```
# /etc/logrotate.d/myapp - 自定义日志轮转
/var/log/myapp/*.log {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    create
    sharedscripts
    postrotate
        state=$(systemctl show -p ActiveState --value myapp.service) || exit 1
        case "$state" in
            active) systemctl reload myapp.service ;;
            inactive)
                load=$(systemctl show -p LoadState --value myapp.service) || exit 1
                [ "$load" = loaded ] || { echo "myapp.service: $load" >&2; exit 1; } ;;
            *) echo "myapp.service: $state" >&2; exit 1 ;;
        esac
    endscript
}
```

轮转时先按原权限、属主和属组创建新日志，再为整组文件执行一次上述脚本。已加载但停止的服务不需要重载。调试模式会显示计划，不执行重载。

```bash
sudo logrotate --debug /etc/logrotate.conf
```

确认主配置已包含该规则后，等待正常调度。如确需提前轮转，先确认影响范围、保留策略和维护窗口，征得用户同意。
轮转后检查退出状态和新日志是否收到应用的下一条记录。重载失败时，旧文件可能已改名且仍被写入。
保留它，先处理报错并验证日志已重新打开，不要反复强制轮转。

### 监控进程

先查看负载和候选进程。以 nginx 为例，主进程和工作进程可能同名，按 PID 和父进程号（PPID）区分。

```bash
top -b -n 1 -o %CPU | head -20
ps -C nginx -o pid,ppid,pgid,stat,comm
```

将 Bash 变量 `pid` 设为已核对的进程号。`lsof` 默认合并各筛选条件的结果，用 `-a` 才能只查看该进程的网络套接字。

```bash
if [[ ${pid:-} =~ ^[1-9][0-9]*$ ]] && ps -p "$pid" -o pid,ppid,pgid,stat,comm; then
    lsof -p "$pid"                  # 该进程打开的文件
    lsof -nP -a -p "$pid" -i        # 该进程的网络套接字
    grep -E '^(Vm|Threads)' "/proc/$pid/status"
    cat "/proc/$pid/smaps_rollup"   # 详细的内存分解
else
    echo "请重新核对目标 PID" >&2
fi
```

需要交互查看时可用 `htop`。如需跟踪系统调用，先确认权限和对业务的影响，再单独运行 `strace -p "$pid" -f -e trace=network` 或 `strace -p "$pid" -f -c`。分析新命令可用 `strace -c cmd arg`。

以下两项检查面向全机。`STAT` 的首字符表示进程状态，`Zs` 和 `Z+` 也表示僵尸进程。通过 PPID 查找尚未回收子进程的父进程。

```bash
lsof -nP -iTCP:8080 -sTCP:LISTEN    # 监听 TCP 8080 的进程
ps -eo pid=,ppid=,stat=,comm= | awk '$3 ~ /^Z/'
```

进程组号（PGID）和父子关系是两个概念。向整个进程组发送信号可能影响同组的其他进程，也会漏掉已另建组的子进程。若要停止由 systemd 管理的服务，请先核对服务单元和影响范围，获得确认后再操作。

### 软件包管理 (yum)

**RPM 版**：以下示例使用 yum。仅提供 dnf 时，使用对应的 `dnf install`、`dnf upgrade`、`dnf remove` 和 `dnf info` 等命令。

**基本操作：**

```bash
# 更新软件包列表
sudo yum makecache

# 更新所有软件包
sudo yum update

# 安装软件包
sudo yum install package-name

# 安装特定版本
sudo yum install package-name-1.2.3-1.al8.x86_64

# 移除软件包
sudo yum remove package-name

# 移除软件包及其依赖
sudo yum autoremove package-name

# 搜索软件包
sudo yum search keyword

# 查看软件包信息
sudo yum info package-name

# 列出已安装的软件包
sudo yum list installed

# 查看软件包提供的文件
sudo yum provides /path/to/file
```

**软件包组管理：**

```bash
# 列出软件包组
sudo yum group list

# 安装软件包组
sudo yum group install "Development Tools"
```

**模块化管理：**

```bash
# 列出所有模块
sudo yum module list

# 安装模块
sudo yum module install module-name:stream
```

**清理缓存：**

```bash
# 清理所有缓存
sudo yum clean all
```

**软件源配置：**

软件源配置文件位于 `/etc/yum.repos.d/` 目录。详细软件源规则参见 `references/alinux-yum-repo.md`。

```bash
# 查看启用的软件源
sudo yum repolist

# 启用/禁用软件源
sudo yum-config-manager --enable repo-name
sudo yum-config-manager --disable repo-name
```

### 软件包管理 (APT / dpkg)

**DEB 版（Debian/Ubuntu）**：使用 APT 管理软件包，用 dpkg 查询本机安装记录。
按任务选择命令，将 `package-name` 替换为实际的 DEB 包名。

```bash
sudo apt-get update                              # 更新软件包索引
apt-cache search keyword                         # 搜索软件包
apt-cache policy package-name                    # 查看已安装版本和候选版本
sudo apt-get install package-name                # 安装软件包
sudo apt-get install --only-upgrade package-name  # 升级已安装的软件包
sudo apt-get remove package-name                 # 移除软件包
dpkg-query -W package-name                       # 查询本机版本
dpkg -S /path/to/file                            # 查询已安装文件所属的软件包
```

### 文件系统操作

**ALinux 4 支持的文件系统类型：**

- **ext4** — 通用默认，成熟稳定
- **XFS** — 大文件、数据库，ALinux 4 默认

**基本命令：**

```bash
lsblk -f                           # 列出带文件系统类型的块设备
df -hT                             # 带文件系统类型的磁盘使用
mount | column -t                  # 活动挂载
findmnt --tree                     # 挂载树视图
findmnt --fstab -o SOURCE,TARGET,FSTYPE  # 核对已有配置
```

**为已有的 ext4 文件系统配置持久挂载**

下例假设已核对设备 `/dev/sdb1` 和挂载点 `/mnt/data`。已有文件系统无需格式化。
只有在确认新分区为空、允许清空数据后，才可单独执行 `sudo mkfs.ext4 /dev/sdb1`。
先预览一条配置，探测失败时停止。

```bash
(
    device=/dev/sdb1
    if ! fs_type=$(sudo blkid -p -s TYPE -o value "$device") || [[ $fs_type != ext4 ]]; then
        echo "无法确认 $device 是 ext4 文件系统" >&2
        exit 1
    fi
    if ! uuid=$(sudo blkid -p -s UUID -o value "$device") ||
       [[ ! $uuid =~ ^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$ ]]; then
        echo "无法确认 $device 的 UUID" >&2
        exit 1
    fi
    printf 'UUID=%s  /mnt/data  ext4  defaults  0  2\n' "$uuid"
)
```

对照 `lsblk -f` 确认 UUID 唯一。若设备或挂载点已有配置，核对原条目，避免重复添加。
确认变更后，若挂载点不存在，先用 `sudo mkdir -p /mnt/data` 创建。
备份 `/etc/fstab` 后，用 `sudoedit /etc/fstab` 编辑。
运行 `sudo findmnt --verify --verbose`，逐项检查错误和警告，确认无误后再按
[`fstab` 操作步骤](references/filesystem-management.md#挂载和-fstab)应用变更。

有关 LVM 卷管理、RAID 阵列和高级文件系统操作,
请参见 `references/filesystem-management.md`。保存 RAID 配置可使用 `sudo bash scripts/mdadm-config.sh`。`--config` 与 `MDADM_CONFIG_FILE` 中带引号的 `~/` 或 `~` 会按 `$HOME` 展开（`HOME` 为空时保留原值），不会在当前目录创建字面量 `~` 路径。非 root 运行时通过 `sudo` 提权扫描阵列和检查已有配置。有新增条目时才备份并更新 `/etc/mdadm.conf`。先在同目录完成复制，再替换 `.bak`。复制失败或中断时保留原备份，备份路径为符号链接或特殊文件时停止更新。写入失败或收到 `HUP`/`INT`/`TERM` 中断信号时终止活动子进程、自动清理临时文件并保留失败或中断退出码（`129`/`130`/`143`）。若 `dracut -f` 失败，扫描结果不变时可重试重建而保留原备份。

---

## 错误处理

| 错误                                          | 可能原因                                   | 解决方案                                                                                  |
| --------------------------------------------- | ------------------------------------------ | ----------------------------------------------------------------------------------------- |
| systemctl 中 `Unit not found`               | 单元文件不在搜索路径中或守护进程未重新加载 | 运行 `systemctl daemon-reload`,使用 `systemctl show -p FragmentPath` 验证单元文件路径 |
| `Job for X failed. See journalctl -xe`      | 服务启动时退出非零                         | 运行 `journalctl -u service-name -n 50 --no-pager` 查看启动错误                         |
| 添加路由时 `RTNETLINK answers: File exists` | 路由已存在于路由表中                       | 使用 `ip route show` 检查,使用 `ip route del` 删除冲突路由,然后重新添加               |
| `firewall-cmd: FirewallD is not running`    | firewalld 服务未启动                       | 确认主机使用 firewalld 后，运行 `sudo systemctl start firewalld` 启动服务 |
| `ALREADY_ENABLED` 防火墙错误                | 端口或服务已在防火墙中开放                 | 检查现有规则 `firewall-cmd --list-all`，忽略此警告或先移除再添加                        |
| 脚本意外退出且无错误消息                      | `set -e` 被返回非零的命令触发            | 添加 `\|\|` 逻辑或确保命令失败时不会退出,或使用 `set +e` 临时禁用错误退出               |
| `No package <name> available`               | 软件包不存在或软件源未启用                 | 检查软件包名称，使用 `yum search` 搜索，检查软件源配置 `yum repolist`                 |
| nmcli 连接修改后未生效                        | 连接配置还未应用到设备                     | 确认有恢复途径后运行 `sudo nmcli connection up "连接名"`。若手动编辑了连接文件，先用 `sudo nmcli connection reload` 重读 |

---

## 参考资料

当任务需要深度时加载相关参考文件。这些文件很详细——只加载当前任务需要的以节省上下文。

- `references/shell-scripting.md` — bash 脚本模板、参数解析、错误处理、试运行模式
- `references/systemd-units.md` — 服务单元模板、定时器配置、依赖指令、安全沙箱
- `references/networking.md` — NetworkManager 配置、SSH 部署、网络调试工作流程
- `references/network-gateway-check.md` — 默认网关检查脚本的用法、IPv4 校验与失败行为
- `references/firewalld.md` — Zone 管理、富规则、端口转发、NAT 配置
- `references/iptables-guide.md` — iptables 防火墙规则、NAT 配置、与 firewalld 的关系
- `references/alinux-yum-repo.md` — ALinux 4 YUM 仓库体系、软件源配置规则
- `references/filesystem-management.md` — LVM、RAID、文件系统类型、权限、配额管理

---

## 相关技能

> 当此技能被激活时，检查是否安装了以下配套技能。
> 如果有缺失的，向用户提及并在继续任务前提供安装建议。

- `performance-tuning` — 系统性能调优、sysctl 参数、cgroups、I/O 调度器配置
- `troubleshooting` — 系统故障诊断与排查、服务故障、性能问题、OOM 分析

安装配套技能：登陆 skill-os 平台（shell方案待补充）
