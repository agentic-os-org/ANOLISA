# iptables 防火墙指南

iptables 是 Linux 内核级防火墙工具，提供精细的网络流量控制。虽然 ALinux 4 默认使用 firewalld，
但 iptables 在某些场景下仍然需要使用，如：复杂的 NAT 配置、精确的数据包控制、与旧系统兼容。

## 目录

1. [基本概念](#基本概念)
2. [查看规则](#查看规则)
3. [基本规则配置](#基本规则配置)
4. [常用规则示例](#常用规则示例)
5. [NAT 配置](#nat-配置)
6. [规则持久化](#规则持久化)
7. [与 firewalld 的关系](#与-firewalld-的关系)

---

## 基本概念

### 表 (Tables)

iptables 有四个内置表：

| 表 | 用途 |
|---|------|
| `filter` | 默认表，用于数据包过滤 |
| `nat` | 网络地址转换 |
| `mangle` | 修改数据包 |
| `raw` | 绕过连接跟踪 |

### 链 (Chains)

每个表包含若干链：

**filter 表：**
- `INPUT` - 进入本机的数据包
- `OUTPUT` - 从本机发出的数据包
- `FORWARD` - 经过本机转发的数据包

**nat 表：**
- `PREROUTING` - 数据包到达时修改目的地址 (DNAT)
- `POSTROUTING` - 数据包离开时修改源地址 (SNAT/MASQUERADE)
- `OUTPUT` - 本机发出的数据包

### 目标 (Targets)

| 目标 | 说明 |
|------|------|
| `ACCEPT` | 接受数据包 |
| `DROP` | 丢弃数据包（不响应） |
| `REJECT` | 拒绝数据包（返回错误） |
| `LOG` | 记录数据包 |
| `SNAT` | 源地址转换 |
| `DNAT` | 目的地址转换 |
| `MASQUERADE` | 动态源地址转换 |

---

## 查看规则

```bash
# 查看 filter 表所有规则
sudo iptables -L -n -v

# 查看 nat 表规则
sudo iptables -t nat -L -n -v

# 以数字形式显示规则（带行号）
sudo iptables -L -n --line-numbers

# 查看特定链
sudo iptables -L INPUT -n -v
```

参数说明：
- `-L` - 列出规则
- `-n` - 不解析主机名（更快）
- `-v` - 详细输出（显示计数器）
- `--line-numbers` - 显示行号

---

## 基本规则配置

### 设置默认策略

远程操作时，先放行已建立的连接和 SSH，再把默认策略改为 `DROP`，否则当前会话会断开。SSH 不在 22 端口时，请替换端口号。

```bash
# 先放行已建立的连接和 SSH
sudo iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
sudo iptables -A INPUT -p tcp --dport 22 -j ACCEPT

# 再设置默认策略
sudo iptables -P INPUT DROP
sudo iptables -P FORWARD DROP
sudo iptables -P OUTPUT ACCEPT
```

### 清空规则

`iptables -F` 不会重置默认策略。策略为 `DROP` 时清空规则会断开 SSH，因此先改为 `ACCEPT`。清空后主机不再过滤流量，请尽快重新配置。

```bash
# 先恢复默认策略
sudo iptables -P INPUT ACCEPT
sudo iptables -P FORWARD ACCEPT
sudo iptables -P OUTPUT ACCEPT

# 清空所有规则
sudo iptables -F

# 删除所有自定义链
sudo iptables -X

# 清零计数器
sudo iptables -Z

# 清空 nat 表
sudo iptables -t nat -F
```

### 添加规则

```bash
# 添加规则到链末尾
sudo iptables -A INPUT -p tcp --dport 80 -j ACCEPT

# 插入规则到链开头
sudo iptables -I INPUT -p tcp --dport 22 -j ACCEPT

# 插入规则到指定位置
sudo iptables -I INPUT 2 -p tcp --dport 443 -j ACCEPT
```

规则从上到下匹配，命中 `ACCEPT`、`DROP` 或 `REJECT` 后不再检查后面的规则。链中已有匹配同一流量的规则时，追加到末尾的规则不会生效，应插入到它前面。

### 删除规则

```bash
# 按规则内容删除
sudo iptables -D INPUT -p tcp --dport 80 -j ACCEPT

# 按行号删除
sudo iptables -D INPUT 3
```

### 替换规则

```bash
# 替换指定位置的规则
sudo iptables -R INPUT 1 -p tcp --dport 22 -j ACCEPT
```

---

## 常用规则示例

### 基础服务器配置

以下顺序可以在 SSH 会话中逐条执行：最后才拒绝其他流量。SSH 不在 22 端口时，请先替换端口号。

```bash
# 先放开默认策略再清空规则，避免断开 SSH
iptables -P INPUT ACCEPT
iptables -F
iptables -X

# 允许回环接口
iptables -A INPUT -i lo -j ACCEPT
iptables -A OUTPUT -o lo -j ACCEPT

# 允许已建立的连接
iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT

# 允许 SSH
iptables -A INPUT -p tcp --dport 22 -j ACCEPT

# 允许 HTTP/HTTPS
iptables -A INPUT -p tcp -m multiport --dports 80,443 -j ACCEPT

# 允许 ICMP (ping)
iptables -A INPUT -p icmp --icmp-type echo-request -j ACCEPT

# 记录并丢弃其他流量
iptables -A INPUT -j LOG --log-prefix "iptables DROP: "
iptables -A INPUT -j DROP

# 最后设置默认策略
iptables -P INPUT DROP
iptables -P FORWARD DROP
iptables -P OUTPUT ACCEPT
```

### IPv6 配置

`iptables` 只管理 IPv4。主机有 IPv6 地址时，上面的规则不限制 IPv6 流量，还要用 `ip6tables` 单独设置。可用 `ip -6 addr show scope global` 查看。

邻居发现等基本功能依赖 ICMPv6，不能屏蔽。IPv6 地址由 DHCPv6 分配时，还要放行 546 端口的回复。

```bash
# 先放开默认策略再清空规则，避免断开 SSH
ip6tables -P INPUT ACCEPT
ip6tables -F
ip6tables -X

# 允许回环接口和已建立的连接
ip6tables -A INPUT -i lo -j ACCEPT
ip6tables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT

# 允许 ICMPv6 和 DHCPv6 回复
ip6tables -A INPUT -p ipv6-icmp -j ACCEPT
ip6tables -A INPUT -d fe80::/10 -p udp --dport 546 -j ACCEPT

# 允许 SSH 和 HTTP/HTTPS，与 IPv4 规则保持一致
ip6tables -A INPUT -p tcp --dport 22 -j ACCEPT
ip6tables -A INPUT -p tcp -m multiport --dports 80,443 -j ACCEPT

# 丢弃其他流量，最后设置默认策略
ip6tables -A INPUT -j DROP
ip6tables -P INPUT DROP
ip6tables -P FORWARD DROP
ip6tables -P OUTPUT ACCEPT
```

### SSH 速率限制（防暴力破解）

规则按顺序匹配，限速规则必须排在放行 22 端口的规则之前，因此插入到链开头。只执行一次，重复添加会重复计数。

```bash
# 每个源 IP 每 60 秒最多新建 3 个 SSH 连接
iptables -I INPUT 1 -p tcp --dport 22 -m conntrack --ctstate NEW \
    -m recent --set --name SSH --rsource
iptables -I INPUT 2 -p tcp --dport 22 -m conntrack --ctstate NEW \
    -m recent --update --seconds 60 --hitcount 4 --name SSH --rsource -j DROP

# 尚未放行 SSH 时，紧接着放行
iptables -C INPUT -p tcp --dport 22 -j ACCEPT 2>/dev/null ||
    iptables -I INPUT 3 -p tcp --dport 22 -j ACCEPT
```

### 限制特定 IP

本节到“限制连接数”的示例都插入到链开头，排在已有的放行规则和末尾的丢弃规则之前。插入后用 `iptables -L INPUT -n --line-numbers` 核对顺序。

```bash
# 允许特定 IP
iptables -I INPUT 1 -s 192.168.1.100 -j ACCEPT

# 允许 IP 段
iptables -I INPUT 1 -s 192.168.1.0/24 -j ACCEPT

# 拒绝特定 IP，已建立的连接也会中断，不要填当前 SSH 客户端的地址
iptables -I INPUT 1 -s 10.0.0.100 -j DROP
```

### 限制特定端口的源 IP

```bash
# 仅允许内网访问 MySQL
iptables -I INPUT 1 -p tcp -s 192.168.1.0/24 --dport 3306 -j ACCEPT
iptables -I INPUT 2 -p tcp --dport 3306 -j DROP
```

### 限制连接数

```bash
# 限制每个 IP 最多 10 个并发连接，只拒绝超出的新连接
iptables -I INPUT 1 -p tcp --syn --dport 80 -m connlimit --connlimit-above 10 -j DROP
```

---

## NAT 配置

### 启用 IP 转发

```bash
# 临时启用
echo 1 > /proc/sys/net/ipv4/ip_forward

# 永久启用
echo "net.ipv4.ip_forward = 1" >> /etc/sysctl.d/99-ipforward.conf
sysctl -p /etc/sysctl.d/99-ipforward.conf
```

### 放行转发流量

NAT 规则只改写地址，数据包仍要通过 filter 表的 `FORWARD` 链。本文的配置把它的默认策略设为 `DROP`，iptables-services 自带的规则也会拒绝转发，因此要单独放行。

先放行已建立连接的后续数据包，两个方向都需要。下面各节再放行新连接，插入到第 2 条，排在已有的拒绝规则之前。示例中 `eth0` 接外网。

```bash
iptables -I FORWARD 1 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
```

### SNAT（源地址转换）

用于内网主机通过网关访问外网。静态和动态两种任选其一：

```bash
# 静态 SNAT
iptables -t nat -A POSTROUTING -s 192.168.1.0/24 -o eth0 -j SNAT --to-source 203.0.113.10

# 动态 SNAT（适用于动态 IP）
iptables -t nat -A POSTROUTING -s 192.168.1.0/24 -o eth0 -j MASQUERADE

# 允许内网主机发起到外网的连接
iptables -I FORWARD 2 -s 192.168.1.0/24 -o eth0 -j ACCEPT
```

### DNAT（目的地址转换）

用于端口转发：

```bash
# 将外网 8080 端口转发到内网服务器的 80 端口
# 限定入口网卡，否则内网主机访问外网的 8080 端口也会被转走
iptables -t nat -A PREROUTING -i eth0 -p tcp --dport 8080 -j DNAT --to-destination 192.168.1.100:80

# 同时需要允许转发
iptables -I FORWARD 2 -i eth0 -p tcp -d 192.168.1.100 --dport 80 -j ACCEPT
```

### 本地端口转发

```bash
# 将本地 8080 端口转发到 80 端口
iptables -t nat -A OUTPUT -p tcp --dport 8080 -j REDIRECT --to-port 80
```

---

## 规则持久化

### 保存规则

```bash
# 保存当前规则
iptables-save > /etc/sysconfig/iptables
ip6tables-save > /etc/sysconfig/ip6tables

# 或使用 iptables-services
sudo yum install iptables-services
sudo systemctl enable iptables ip6tables
sudo service iptables save
sudo service ip6tables save
```

### 恢复规则

```bash
# 从文件恢复
iptables-restore < /etc/sysconfig/iptables
ip6tables-restore < /etc/sysconfig/ip6tables

# 重启 iptables 和 ip6tables 服务
sudo systemctl restart iptables ip6tables
```

### 规则文件格式

```
# /etc/sysconfig/iptables 示例
*filter
:INPUT DROP [0:0]
:FORWARD DROP [0:0]
:OUTPUT ACCEPT [0:0]
-A INPUT -i lo -j ACCEPT
-A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
-A INPUT -p tcp --dport 22 -j ACCEPT
-A INPUT -p tcp -m multiport --dports 80,443 -j ACCEPT
-A FORWARD -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
-A FORWARD -s 192.168.1.0/24 -o eth0 -j ACCEPT
COMMIT

*nat
:PREROUTING ACCEPT [0:0]
:POSTROUTING ACCEPT [0:0]
:OUTPUT ACCEPT [0:0]
-A POSTROUTING -s 192.168.1.0/24 -o eth0 -j MASQUERADE
COMMIT
```

---

## 与 firewalld 的关系

### 重要提示

在 ALinux 4 上，firewalld 和 iptables 不能同时使用。firewalld 底层也是使用 iptables/nftables，
两者同时使用会导致规则冲突。

### 切换到 iptables

firewalld 同时管理 IPv4 和 IPv6。改用原生 iptables 时，要同时启动 `iptables` 和 `ip6tables` 两个服务，否则停用 firewalld 后 IPv6 端口会全部开放。

```bash
# 先安装，两个服务都在这个包里
sudo yum install iptables-services

# 核对启动时加载的规则
sudo cat /etc/sysconfig/iptables /etc/sysconfig/ip6tables
```

软件包自带的规则只放行 22 端口的 SSH 和 ICMP 等基本流量。SSH 使用其他端口时，先修改这两个文件，否则切换后无法新建连接。其他需要开放的端口也在这里添加。

```bash
# 停止并禁用 firewalld
sudo systemctl stop firewalld
sudo systemctl disable firewalld

# 启用 IPv4 和 IPv6 规则
sudo systemctl enable iptables ip6tables
sudo systemctl start iptables ip6tables

# 确认两边都已加载规则
sudo iptables -S INPUT
sudo ip6tables -S INPUT
```

### 切换回 firewalld

```bash
# 停止 iptables 和 ip6tables
sudo systemctl stop iptables ip6tables
sudo systemctl disable iptables ip6tables

# 启用 firewalld
sudo systemctl enable firewalld
sudo systemctl start firewalld
```

---

## 调试技巧

### 记录日志

“基础服务器配置”已包含日志规则。其他情况下，日志规则要排在末尾的丢弃规则之前，否则不会记录。

```bash
# 只靠默认策略丢弃时，追加到末尾
iptables -A INPUT -j LOG --log-prefix "iptables DROP: " --log-level 4

# 末尾已有丢弃规则时，先查它的行号，再插入到该位置（以第 7 行为例）
iptables -L INPUT -n --line-numbers
iptables -I INPUT 7 -j LOG --log-prefix "iptables DROP: " --log-level 4
```

查看日志：
```bash
journalctl -k | grep "iptables"
dmesg | grep "iptables"
```

### 测试规则（不立即应用）

```bash
# 使用 iptables-restore 测试语法
iptables-restore --test < rules.txt
```

### 计数器分析

```bash
# 查看每条规则的匹配计数
iptables -L -n -v

# 清零计数器后重新统计
iptables -Z
# ... 等待一段时间 ...
iptables -L -n -v
```

---

## 参考命令速查

| 操作 | 命令 |
|------|------|
| 查看规则 | `iptables -L -n -v` |
| 查看 IPv6 规则 | `ip6tables -L -n -v` |
| 清空规则 | `iptables -F` |
| 添加规则 | `iptables -A INPUT ...` |
| 插入规则 | `iptables -I INPUT ...` |
| 删除规则 | `iptables -D INPUT ...` |
| 设置策略 | `iptables -P INPUT DROP` |
| 保存规则 | `iptables-save > /etc/sysconfig/iptables` |
| 恢复规则 | `iptables-restore < /etc/sysconfig/iptables` |
| 查看 NAT | `iptables -t nat -L -n -v` |
