# 网络配置指南

本文档详细介绍 ALinux 4 环境下的网络配置，包括 NetworkManager、SSH 和网络调试。

---

## 目录

1. [NetworkManager (nmcli/nmtui)](#networkmanager)
2. [SSH 配置](#ssh-配置)
3. [网络调试工作流程](#网络调试工作流程)
4. [常用网络工具](#常用网络工具)

---

## NetworkManager

ALinux 4 使用 NetworkManager 管理网络，主要工具为 `nmcli`（命令行）和 `nmtui`（TUI 界面）。

### 查看网络状态

```bash
# 查看所有连接
nmcli connection show

# 查看活动连接
nmcli connection show --active

# 查看设备状态
nmcli device status

# 查看连接详情
nmcli connection show "System eth0"

# 查看设备详情
nmcli device show eth0
```

### 配置 IP 地址

下面用连接名 `System eth0`、设备名 `eth0` 举例。先核对实际连接和原有设置。
重新激活连接可能中断 SSH，远程操作前请确认有控制台或其他恢复途径。

```bash
nmcli -f NAME,UUID,DEVICE connection show --active
nmcli -f ipv4.method,ipv4.addresses,ipv4.gateway connection show "System eth0"
```

**设置静态 IPv4 地址**。下例会替换该连接的 IPv4 地址列表和网关。

```bash
sudo nmcli connection modify "System eth0" \
    ipv4.addresses 192.168.1.100/24 \
    ipv4.gateway 192.168.1.1 \
    ipv4.method manual
```

**从上例切回 DHCP**。单独设置 `ipv4.method auto` 会保留手动地址和网关。
确认网关仍是上例的 `192.168.1.1` 且不再需要后，移除指定地址并清空网关。
其他附加地址、手动 DNS 和静态路由保持不变。

```bash
sudo nmcli connection modify "System eth0" \
    ipv4.method auto \
    -ipv4.addresses 192.168.1.100/24 \
    ipv4.gateway ""
```

如需手动指定 DNS 和搜索域，可单独设置。

```bash
sudo nmcli connection modify "System eth0" ipv4.dns "8.8.8.8 8.8.4.4"
sudo nmcli connection modify "System eth0" ipv4.dns-search "example.com"
```

**应用并核对**。完成所需修改后，重新激活连接并检查设备的实际地址和网关。
`nmcli connection reload` 只从磁盘重读连接文件，不能代替激活操作。

```bash
sudo nmcli connection up "System eth0" ifname eth0
nmcli -f GENERAL.CONNECTION,IP4.ADDRESS,IP4.GATEWAY,DHCP4.OPTION device show eth0
```

### 创建新连接

```bash
# 创建静态 IP 连接
sudo nmcli connection add \
    con-name "my-static" \
    type ethernet \
    ifname eth1 \
    ipv4.addresses 10.0.0.100/24 \
    ipv4.gateway 10.0.0.1 \
    ipv4.dns "8.8.8.8" \
    ipv4.method manual

# 创建 DHCP 连接
sudo nmcli connection add \
    con-name "my-dhcp" \
    type ethernet \
    ifname eth1 \
    ipv4.method auto
```

### 删除和禁用连接

```bash
# 断开连接
sudo nmcli connection down "System eth0"

# 删除连接
sudo nmcli connection delete "my-static"
```

### TUI 界面

```bash
# 打开交互式网络配置界面
nmtui
```

---

## SSH 配置

### 生成和部署密钥

```bash
# 生成现代密钥对（推荐 ed25519）
ssh-keygen -t ed25519 -C "admin@example.com"

# 或使用 RSA（兼容性更好）
ssh-keygen -t rsa -b 4096 -C "admin@example.com"

# 部署公钥到远程服务器
ssh-copy-id admin@server

# 手动部署（如果 ssh-copy-id 不可用）
cat ~/.ssh/id_ed25519.pub | ssh admin@server \
    'umask 077; mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod go-w ~/.ssh ~/.ssh/authorized_keys'
```

`~/.ssh` 或 `authorized_keys` 允许同组或其他用户写入时，sshd 会忽略其中的公钥。部分系统的默认 umask 是 `002`，所以上面的命令同时设置了权限。

### sshd_config 基本设置

ALinux 4 的 `/etc/ssh/sshd_config` 开头就加载 `sshd_config.d/*.conf`。下面这些单值选项以先读到的为准，写在主配置后面的值会被已有的 drop-in 覆盖，且不会报错。例如系统自带的 `50-redhat.conf` 开启了 X11 转发，云镜像也可能用其他文件开启密码登录。

drop-in 按文件名顺序加载。用 `sudoedit /etc/ssh/sshd_config.d/00-hardening.conf` 新建一个排在最前的文件，只写需要的设置。启用 `AllowGroups` 前，先确认当前登录账号属于其中的组。

```
# 禁止 root 登录
PermitRootLogin no

# 禁用密码认证（仅密钥）
PasswordAuthentication no
PubkeyAuthentication yes

# 禁用 X11 转发
X11Forwarding no

# 登录超时和重试限制
LoginGraceTime 30
MaxAuthTries 4

# 仅允许特定组
AllowGroups sshusers admins

# 连接保活
ClientAliveInterval 300
ClientAliveCountMax 3
```

### 验证和重启

```bash
# 重启前验证配置语法
sudo sshd -t

# 查看合并后实际生效的值
sudo sshd -T | grep -E '^(permitrootlogin|passwordauthentication|pubkeyauthentication|x11forwarding|logingracetime|maxauthtries|allowgroups|clientalive[a-z]+) '
```

`sshd -t` 只检查语法。逐项对照 `sshd -T` 的输出和刚写入的值，不一致时先查找更早加载的配置，不要重启。主配置没有 `Include` 时 drop-in 不会加载，需要直接修改主配置中的对应选项。`Match` 块可能对部分用户使用其他值，可用 `sudo sshd -T -C user=用户名,host=客户端主机名,addr=客户端地址` 核对。

```bash
# 重启 sshd（保持当前会话打开直到验证通过）
sudo systemctl restart sshd

# 在关闭旧会话前从新会话验证
ssh -v user@host
```

> **重要**：在验证新会话正常工作之前，永远不要关闭现有的 SSH 会话。

---

## 网络调试工作流程

按自上而下的顺序排查：

### 1. 检查接口状态和 IP 分配

```bash
ip addr show
ip link show
```

### 2. 检查路由表

```bash
ip route show
# 预期：通过网关的默认路由，本地子网路由
```

### 3. 测试网关可达性

```bash
bash scripts/network_gateway.sh
```

> 脚本只选取第一条使用 `via` 形式的 IPv4 默认网关再执行 `ping`，避免多默认路由时把多个网关地址展开成额外参数；可通过正整数环境变量 `PING_COUNT` 调整发包次数（默认 `4`，须为不超过 `2147483647` 的正整数，非法值在查询路由前以状态 2 退出）；找不到有效 IPv4 默认网关时以状态 1 退出。详见 `references/network-gateway-check.md`。

### 4. 测试 DNS 解析

```bash
# 直接到外部解析器
dig +short google.com @8.8.8.8

# 使用系统解析器（systemd-resolved）
resolvectl query google.com

# 检查配置的解析器
cat /etc/resolv.conf
```

### 5. 检查监听端口和所属进程

```bash
ss -tulpn
# -t: TCP  -u: UDP  -l: 监听  -p: 进程  -n: 不解析名称
```

### 6. 测试特定端口连通性

```bash
# 使用 netcat
nc -zv 10.0.0.5 5432

# 使用 bash 内置
timeout 3 bash -c "</dev/tcp/10.0.0.5/5432" && echo open || echo closed
```

### 7. 追踪路径

```bash
# ICMP 路径追踪
traceroute -n 8.8.8.8

# 带统计的连续路径（比 traceroute 更好）
mtr --report 8.8.8.8
```

### 8. 捕获流量进行深度检查

```bash
# 捕获 eth0 上与主机的所有 443 端口流量
sudo tcpdump -i eth0 -n host 10.0.0.5 and port 443 -w /tmp/capture.pcap

# 不保存的快速查看
sudo tcpdump -i eth0 -n port 53   # 实时查看 DNS 查询
```

---

## 常用网络工具

| 工具 | 层级 | 用途 |
|------|------|------|
| `ip addr` / `ip link` | L2/L3 | 接口状态、IP 地址、路由 |
| `ip route` | L3 | 路由表检查和管理 |
| `ss -tulpn` | L4 | 监听端口、套接字状态、所属进程 |
| `dig` / `resolvectl` | DNS | 名称解析调试 |
| `traceroute` / `mtr` | L3 | 路径追踪、逐跳延迟 |
| `tcpdump` | L2-L7 | 深度检查的数据包捕获 |
| `nc` (netcat) | L4 | 端口连通性测试 |
| `curl` / `wget` | L7 | HTTP/HTTPS 测试 |

---

## 常见问题排查

| 问题 | 可能原因 | 解决方案 |
|------|----------|----------|
| nmcli 连接修改后未生效 | 需要重新启用连接 | `sudo nmcli connection up "连接名"` |
| DNS 解析失败 | DNS 服务器配置错误 | 检查 `/etc/resolv.conf` 或 nmcli dns 设置 |
| 无法 ping 网关 | 接口未启用或 IP 配置错误 | 检查 `ip addr` 和 `ip link` |
| 添加路由时 `File exists` | 路由已存在 | 先 `ip route del` 再添加 |
| SSH 连接超时 | 防火墙阻止或网络不通 | 检查 firewalld 规则和网络连通性 |
