# 文件系统管理指南

管理 Linux 文件系统、LVM、RAID、权限和存储的完整参考。

## 目录

1. [文件系统类型](#文件系统类型)
2. [逻辑卷管理器 (LVM)](#逻辑卷管理器-lvm)
3. [RAID 配置](#raid-配置)
4. [挂载和 fstab](#挂载和-fstab)
5. [权限和 ACL](#权限和-acl)
6. [磁盘使用管理](#磁盘使用管理)

## 文件系统类型

### 对比

| 文件系统 | 最佳用途 | 最大文件大小 | 快照 | 说明 |
|----------|----------|--------------|------|------|
| **ext4** | 通用 | 16 TB | 否 | 大多数发行版的默认选择，成熟稳定 |
| **XFS** | 大文件、数据库 | 8 EB | 否 | RHEL 默认，性能优秀 |
| **Btrfs** | 快照、写时复制 | 16 EB | 是 | 现代特性，写时复制 |
| **ZFS** | 企业级、数据完整性 | 16 EB | 是 | 不在主线内核中，适用于 NAS/存储 |

### 创建文件系统

**ext4:**
```bash
sudo mkfs.ext4 /dev/sdb1
sudo mkfs.ext4 -L mylabel /dev/sdb1     # 带标签
```

**XFS:**
```bash
sudo mkfs.xfs /dev/sdb1
sudo mkfs.xfs -L mylabel /dev/sdb1
```

**Btrfs:**
```bash
sudo mkfs.btrfs /dev/sdb1
sudo mkfs.btrfs -L mylabel /dev/sdb1
```

## 逻辑卷管理器 (LVM)

### LVM 概念

**三层结构:**
1. **物理卷 (PV)** - 原始磁盘/分区
2. **卷组 (VG)** - PV 的池
3. **逻辑卷 (LV)** - 从 VG 创建的虚拟分区

### 创建 LVM 设置

**步骤 1: 创建物理卷**
```bash
sudo pvcreate /dev/sdb
sudo pvcreate /dev/sdc

# 查看 PV
sudo pvdisplay
sudo pvs
```

**步骤 2: 创建卷组**
```bash
sudo vgcreate vg_data /dev/sdb /dev/sdc

# 查看 VG
sudo vgdisplay
sudo vgs
```

**步骤 3: 创建逻辑卷**
```bash
# 固定大小
sudo lvcreate -L 10G -n lv_data vg_data

# VG 百分比
sudo lvcreate -l 100%FREE -n lv_data vg_data

# 查看 LV
sudo lvdisplay
sudo lvs
```

**步骤 4: 创建文件系统**
```bash
sudo mkfs.ext4 /dev/vg_data/lv_data
```

**步骤 5: 挂载**
```bash
sudo mkdir /mnt/data
sudo mount /dev/vg_data/lv_data /mnt/data
```

### 扩展 LVM 卷

**扩展 LV:**
```bash
# 增加 5GB
sudo lvextend -L +5G /dev/vg_data/lv_data

# 使用所有可用空间
sudo lvextend -l +100%FREE /dev/vg_data/lv_data
```

**调整文件系统大小:**
```bash
# ext4
sudo resize2fs /dev/vg_data/lv_data

# XFS
sudo xfs_growfs /mnt/data

# Btrfs
sudo btrfs filesystem resize max /mnt/data
```

**一步扩展和调整:**
```bash
sudo lvextend -L +5G --resizefs /dev/vg_data/lv_data
```

### 缩减 LVM 卷

**警告：缩容可能导致数据丢失。** 下面仅以单独挂载、使用默认挂载选项的普通 ext4
数据卷从 10 GiB 缩至 8 GiB 为例。不要用于 XFS、根卷、加密层或共享卷。
先验证可恢复的备份，在维护窗口停止读写和自动挂载，用 `lvs` 和 `df -hT`
核对卷、挂载点及可用空间，确认目标大小能容纳数据并留有余量。

以下命令需要 `lvm2`、`e2fsprogs` 和 `util-linux`。按实际情况修改前三个变量。
使用 [lvreduce --resizefs](https://man7.org/linux/man-pages/man8/lvreduce.8.html)
先缩小文件系统，成功后再缩小逻辑卷。

```bash
(
    lv=/dev/vg_data/lv_data
    mnt=/mnt/data
    size=8G
    printf '确认已备份并将 %s（%s）缩至 %s？输入卷路径继续：' "$lv" "$mnt" "$size"
    IFS= read -r answer || exit 1
    [[ $answer == "$lv" ]] || exit 1

    dev=$(mountpoint -x "$lv") || exit 1
    mounted=$(findmnt -nro MAJ:MIN,FSTYPE,FSROOT -M "$mnt") || exit 1
    targets=$(findmnt -nro TARGET -S "$dev") || exit 1
    if [[ -z $dev || $mounted != "$dev ext4 /" || $targets != "$mnt" ]]; then
        echo "请核对设备、文件系统和挂载点，排除重复挂载" >&2
        exit 1
    fi

    sudo umount "$mnt" || exit "$?"
    sudo e2fsck -fn "$lv" || exit "$?"
    sudo lvreduce --resizefs -L "$size" "$lv" || exit "$?"
    sudo mount "$lv" "$mnt"
)
```

卸载后若检查或缩容失败，先保持卸载状态，核对文件系统、逻辑卷实际大小和报错。
不要跳过检查单独运行 `lvreduce`。重新挂载成功后，用 `lvs`、`df -hT` 和抽样读取核验。

### LVM 快照

```bash
# 创建快照 (原始大小的 10% 用于变更)
sudo lvcreate -L 1G -s -n lv_data_snap /dev/vg_data/lv_data

# 挂载快照（按文件系统二选一）
sudo mkdir /mnt/snapshot
# ext4
sudo mount /dev/vg_data/lv_data_snap /mnt/snapshot
# XFS：快照与原卷 UUID 相同，必须加 nouuid
sudo mount -o nouuid /dev/vg_data/lv_data_snap /mnt/snapshot
```

**从快照恢复**

合并会把原卷退回创建快照时的状态，此后的改动全部丢失，完成后快照自动删除。先停止读写并备份仍需要的新数据。

原卷或快照仍在使用时，`lvconvert --merge` 只登记合并，仍返回 0。此时数据没有恢复，
继续写入原卷的内容会在下次激活时丢失。下面先卸载两者，确认都已关闭再合并。按实际情况修改前四个变量。

```bash
(
    lv=/dev/vg_data/lv_data
    snap=/dev/vg_data/lv_data_snap
    mnt=/mnt/data
    snap_mnt=/mnt/snapshot
    printf '确认将 %s 退回快照 %s，丢弃之后的改动？输入快照路径继续：' "$lv" "$snap"
    IFS= read -r answer || exit 1
    [[ $answer == "$snap" ]] || exit 1

    for dir in "$snap_mnt" "$mnt"; do
        if mountpoint -q "$dir"; then
            sudo umount "$dir" || exit "$?"
        fi
    done
    in_use=$(sudo lvs --noheadings -o lv_device_open "$lv" "$snap") || exit "$?"
    if [[ $in_use == *open* ]]; then
        echo "原卷或快照仍在使用，未合并" >&2
        exit 1
    fi

    sudo lvconvert --merge "$snap" || exit "$?"
    sudo mount "$lv" "$mnt"
)
```

重新挂载后抽样核对数据。若之前的合并显示 `Delaying merge since origin is open`，请停止写入并卸载原卷，
再依次运行 `sudo lvchange -an vg_data/lv_data` 和 `sudo lvchange -ay vg_data/lv_data`。
根卷无法在线卸载，合并会在下次启动时进行，登记后应尽快重启，重启前的新写入都会丢失。

**删除快照**

不需要恢复时，先卸载快照再删除，原卷不受影响：

```bash
sudo umount /mnt/snapshot
sudo lvremove /dev/vg_data/lv_data_snap
```

## RAID 配置

### RAID 级别

| 级别 | 描述 | 最少磁盘 | 可用空间 | 容错能力 |
|------|------|----------|----------|----------|
| RAID 0 | 条带化 | 2 | 100% | 无 (任何磁盘故障 = 数据丢失) |
| RAID 1 | 镜像 | 2 | 50% | N-1 个磁盘 |
| RAID 5 | 条带化 + 奇偶校验 | 3 | (N-1)/N | 1 个磁盘 |
| RAID 6 | 条带化 + 双重奇偶校验 | 4 | (N-2)/N | 2 个磁盘 |
| RAID 10 | 镜像 + 条带化 | 4 | 50% | 每个镜像 1 个磁盘 |

### 使用 mdadm 创建软件 RAID

**安装 mdadm:**
```bash
sudo apt install mdadm              # Ubuntu/Debian
sudo dnf install mdadm              # RHEL/Fedora
```

**创建 RAID 1 (镜像):**
```bash
sudo mdadm --create /dev/md0 \
    --level=1 \
    --raid-devices=2 \
    /dev/sdb /dev/sdc

# 监控创建过程
watch cat /proc/mdstat
```

**创建 RAID 5:**
```bash
sudo mdadm --create /dev/md0 \
    --level=5 \
    --raid-devices=3 \
    /dev/sdb /dev/sdc /dev/sdd
```

**创建文件系统并挂载:**
```bash
sudo mkfs.ext4 /dev/md0
sudo mkdir /mnt/raid
sudo mount /dev/md0 /mnt/raid
```

**保存 RAID 配置 (Alinux4/RHEL):**

如果 `--config` 后直接跟着 `--dry-run`、`--help`、`-h` 或 `--config`，脚本会提示缺少路径并以状态码 2 退出，不扫描阵列、写入配置或重建 initramfs。文件名与选项相同时，请显式指定路径，例如用 `--config ./--dry-run` 指定名为 `--dry-run` 的文件。要预览操作，请单独传入 `--dry-run`。

`--config` 和 `MDADM_CONFIG_FILE` 指定的是配置文件路径。若该路径指向目录，或需要备份时 `<配置文件路径>.bak` 指向目录，脚本会报错并停止，不改写配置，也不重建 initramfs。首次创建配置或扫描结果不变时无需备份。

```bash
# 在 alinux-admin 技能目录中运行，先核对阵列和目标系统
sudo bash scripts/mdadm-config.sh
```

脚本需要 root 权限。若 `mdadm --detail --scan` 失败或未找到阵列，脚本会停止，不写配置，也不重建 initramfs。有新增阵列行时，脚本先将已有的 `/etc/mdadm.conf` 备份为 `/etc/mdadm.conf.bak`，再合并写入，保留已有的 MAILADDR、PROGRAM、ARRAY 和注释；写入失败或收到 `HUP`/`INT`/`TERM` 中断信号时会先终止活动子进程、清理临时文件，并保留失败或中断退出码（`129`/`130`/`143`）。

收到中断信号后，脚本先向活动子进程发送 `TERM`。如果子进程在宽限期后仍未退出，脚本会发送 `KILL`，等待回收子进程后再清理临时文件。`MDADM_TERM_GRACE_SECONDS` 可设为 1 到 60 的十进制整数（秒），未设置或格式无效时使用 5 秒。

脚本每次都用 `awk` 检查合并结果，包括扫描没有新增行时的重试。若多条 `ARRAY` 记录指定了同一个设备名，脚本会报告该名称并停止，保留配置和备份，也不会重建 initramfs。请对照扫描结果核对现有阵列的 UUID 和设备名，确认冲突原因后再重试。完全相同的扫描行仍只写一次。

如果 `dracut -f` 失败或被中断，先排查原因再重试。检查通过且扫描结果没有新增行时，脚本仍会重建 initramfs，并保留原备份。Debian/Ubuntu 使用 `/etc/mdadm/mdadm.conf` 和 `sudo update-initramfs -u`。

**检查 RAID 状态:**
```bash
cat /proc/mdstat
sudo mdadm --detail /dev/md0
```

**添加备用磁盘:**
```bash
sudo mdadm --add /dev/md0 /dev/sde
```

**移除故障磁盘:**
```bash
sudo mdadm --fail /dev/md0 /dev/sdb
sudo mdadm --remove /dev/md0 /dev/sdb
# 更换磁盘
sudo mdadm --add /dev/md0 /dev/sdf
```

## 挂载和 fstab

### 手动挂载

```bash
# 挂载文件系统
sudo mount /dev/sdb1 /mnt/data

# 带选项挂载
sudo mount -o rw,noexec,nosuid /dev/sdb1 /mnt/data

# 按标签挂载
sudo mount LABEL=mylabel /mnt/data

# 按 UUID 挂载
sudo mount UUID=xxxx-xxxx /mnt/data

# 用不同选项重新挂载
sudo mount -o remount,ro /mnt/data

# 卸载
sudo umount /mnt/data
```

### /etc/fstab 配置

**格式:**
```
<设备> <挂载点> <类型> <选项> <转储> <检查>
```

**示例**（同一挂载点的写法任选一种，替换设备、UUID 或标签后再使用）
```text
# /etc/fstab

# 按设备
/dev/sdb1  /mnt/data  ext4  defaults  0  2

# 按 UUID (推荐)
UUID=xxx-xxx  /mnt/data  ext4  defaults  0  2

# 按标签
LABEL=mylabel  /mnt/data  ext4  defaults  0  2

# 带特定选项
UUID=xxx  /mnt/data  ext4  rw,noexec,nosuid  0  2

# NFS 挂载
server:/export  /mnt/nfs  nfs  defaults  0  0

# 临时文件系统
tmpfs  /tmp  tmpfs  defaults,noatime,mode=1777  0  0
```

**常用挂载选项:**
- `defaults` - rw, suid, dev, exec, auto, nouser, async
- `ro` - 只读
- `rw` - 读写
- `noexec` - 不允许程序执行
- `nosuid` - 忽略 SUID 位
- `nodev` - 不解释块特殊设备
- `noatime` - 不更新访问时间 (性能)
- `nodiratime` - 不更新目录访问时间
- `nofail` - 设备缺失时不导致启动失败

**检查并应用 fstab 变更**

1. 先用 `lsblk -f` 和 `findmnt --fstab -o SOURCE,TARGET,FSTYPE` 核对设备、文件系统类型和已有条目。确认 UUID 唯一，避免为同一挂载点重复添加配置。
2. 确认变更范围。若挂载点不存在，先用 `sudo mkdir -p /mnt/data` 创建。备份 `/etc/fstab`，用 `sudoedit /etc/fstab` 编辑。先检查配置，再执行挂载。

```bash
sudo findmnt --verify --verbose
```

3. 即使退出码为 0，也要核实警告。若设备无法解析或类型不匹配，先修正条目或恢复备份，再重新检查。不要用 `mount -a` 做验证，它会尝试挂载其他条目。
4. 在 systemd 主机上，通过检查后运行 `sudo systemctl daemon-reload`。用 `findmnt --mountpoint /mnt/data` 查看实际挂载。已挂载时核对来源、类型和选项，避免重复挂载。
5. 仅在确认目录未挂载且为空、用户允许挂载时，执行 `sudo mount /mnt/data`，再用 `findmnt --mountpoint /mnt/data` 核实结果。

## 权限和 ACL

### 标准权限

**权限类型:**
- **r** (4) - 读
- **w** (2) - 写
- **x** (1) - 执行

**三个组:**
- 所有者
- 组
- 其他

**示例:**
```bash
# 符号模式
chmod u+x file                     # 为用户添加执行权限
chmod g+w file                     # 为组添加写权限
chmod o-r file                     # 移除其他人的读权限
chmod a+x file                     # 为所有人添加执行权限

# 数字模式
chmod 644 file                     # rw-r--r--
chmod 755 file                     # rwxr-xr-x
chmod 600 file                     # rw-------
chmod 777 file                     # rwxrwxrwx (避免使用！)

# 递归，仅用于允许所有人读取的目录
chmod -R u=rwX,go=rX directory
```

大写 `X` 只给目录和已有执行权限的文件添加执行权限。`chmod -R 755` 会让所有文件都可执行。
两种写法都会让其他用户读到原本私密的文件，例如权限为 600 的密钥，执行前先核对目录内容。

**更改所有权:**
```bash
chown user file                    # 更改所有者
chown user:group file              # 更改所有者和组
chown -R user:group directory      # 递归
chgrp group file                   # 仅更改组
```

**特殊权限:**
```bash
# SUID (Set User ID) - 4000
chmod u+s executable               # 以文件所有者身份运行
chmod 4755 executable

# SGID (Set Group ID) - 2000
chmod g+s executable               # 以文件组身份运行
chmod g+s directory                # 新文件继承目录组
chmod 2755 directory

# Sticky bit - 1000
chmod +t directory                 # 只有所有者可以删除文件
chmod 1777 /tmp                    # /tmp 的典型设置
```

### 访问控制列表 (ACL)

扩展权限，超越标准的所有者/组/其他。

**查看 ACL:**
```bash
getfacl file
```

**设置 ACL:**
```bash
# 给用户特定权限
setfacl -m u:username:rw file

# 给组特定权限
setfacl -m g:groupname:rx file

# 移除 ACL
setfacl -x u:username file

# 移除所有 ACL
setfacl -b file

# 目录的默认 ACL (新文件和新子目录继承)
setfacl -d -m u:username:rwX directory

# 递归
setfacl -R -m u:username:rwX directory
```

进入目录需要执行权限。只授予 `rw` 时，用户能列出文件名，但打不开其中的文件。大写 `X` 会给目录加上执行权限，普通文件不受影响。
默认 ACL 只影响之后新建的条目，已有内容用递归命令授权。用户还需要有权进入上级目录。

**复制 ACL:**
```bash
getfacl file1 | setfacl --set-file=- file2
```

## 磁盘使用管理

### 检查磁盘使用

**文件系统使用:**
```bash
df -h                              # 人类可读
df -i                              # Inode 使用
df -T                              # 显示文件系统类型
df -h /path                        # 特定挂载点
```

**目录使用:**
```bash
du -sh /path                       # 摘要
du -h --max-depth=1 /path          # 仅一层深度
du -sh /* | sort -h                # 按大小排序
ncdu /path                         # 交互式 (需安装)
```

**查找大文件:**
```bash
find /path -type f -size +100M     # 大于 100MB 的文件
find /path -type f -size +100M -exec ls -lh {} \;

# 最大的 10 个文件
find /path -type f -exec du -h {} + | sort -rh | head -10
```

**查找大目录:**
```bash
du -h /path | sort -rh | head -20
```

### 清理磁盘空间

**日志文件:**
```bash
# 查找大日志
find /var/log -type f -size +10M

# 只检查日志轮转计划和 journal 占用
sudo logrotate --debug /etc/logrotate.conf
journalctl --disk-usage
```

确认应用、日志类型和保留要求后再决定是否清理。普通文件参见[应用文件日志轮转](../SKILL.md#应用文件日志轮转)。
不要直接截断正在写入的日志，也不要为单个文件强制轮转全机日志。
journal 的占用统计包含活动日志，清理只影响归档。请按[管理磁盘空间](../SKILL.md#管理磁盘空间)中的说明核对保留策略并征得用户同意。

**软件包缓存:**
```bash
# Ubuntu/Debian
sudo apt clean
sudo apt autoremove

# RHEL/Fedora
sudo dnf clean all
```

**临时文件:**

不要只按访问时间（atime）删除。持续写入但没有被读取的文件，atime 不会更新，使用 `noatime` 挂载时读取也不更新，正在使用的文件会被误删。
systemd 主机通常已有每日运行的清理任务。它同时参考访问、修改和状态变更时间，并保护运行中服务的私有临时目录。先核对规则和计划：

```bash
# 最后一列是保留时间，没有该列则不会按时间清理
systemd-tmpfiles --cat-config | grep -E '^[^#[:space:]]+[[:space:]]+/(var/)?tmp([/[:space:]]|$)'
systemctl list-timers systemd-tmpfiles-clean.timer

# 只列出三个时间都已过期的文件，天数按上面的规则调整
sudo find /tmp -xdev -type f -atime +10 -mtime +10 -ctime +10 -print
sudo find /var/tmp -xdev -type f -atime +30 -mtime +30 -ctime +30 -print
```

列表只供估算，可能与实际清理范围不同。向用户说明规则和影响并征得同意后，再按现有规则提前清理一次：

```bash
sudo systemd-tmpfiles --clean --prefix=/tmp --prefix=/var/tmp
```

**已删除但仍打开的文件:**
```bash
# 查找持有已删除文件的进程
sudo lsof | grep deleted

# 重启服务以释放
systemctl restart service_name
```

## 最佳实践

1. **始终在 fstab 中使用 UUID** (设备名称可能改变)
2. **重启前用 `findmnt --verify --verbose` 检查 fstab，并核实目标挂载点**
3. **LVM 操作前备份数据**
4. **使用 LVM 以获得灵活性** (易于调整大小)
5. **定期监控 RAID 阵列**
6. **设置适当的权限** (最小权限原则)
7. **使用 noatime/nodiratime 提升性能**
8. **定期进行文件系统检查** (在维护窗口期间执行 fsck)

## 参考资料

- mount(8): `man mount`
- fstab(5): `man fstab`
- lvm(8): `man lvm`
- mdadm(8): `man mdadm`
- chmod(1): `man chmod`
- setfacl(1): `man setfacl`
