# ECS Metadata 服务

## 什么是 Metadata 服务？

ECS Metadata 是阿里云 ECS 实例内置的一个 HTTP 服务，用于提供当前实例的元数据信息。**无需配置 AccessKey，实例内部可直接访问**。

---

## 访问端点

| 版本 | 端点 URL | 说明 |
|------|----------|------|
| V1 | `http://100.100.100.200/latest/meta-data/` | 无需 token，直接访问 |
| V2 | `http://100.100.100.200/latest/meta-data/` | 需要 `X-aliyun-ecs-metadata-token` 请求头，更安全 |

> V1 和 V2 使用相同的 metadata 路径；V2 的区别是先在 `PUT http://100.100.100.200/latest/api/token` 获取 token，再在请求头中携带。`169.254.169.254` 是 AWS/GCP/Azure 的链路本地 metadata 地址，不是阿里云 ECS metadata 端点。

---

## 常用 Metadata 字段

### 实例基本信息

```bash
curl http://100.100.100.200/latest/meta-data/instance-id            # 实例 ID
curl http://100.100.100.200/latest/meta-data/instance/instance-name # 实例名称
curl http://100.100.100.200/latest/meta-data/instance/instance-type # 实例规格
curl http://100.100.100.200/latest/meta-data/region-id              # 地域 ID
curl http://100.100.100.200/latest/meta-data/zone-id                # 可用区 ID
curl http://100.100.100.200/latest/meta-data/hostname               # 主机名
curl http://100.100.100.200/latest/meta-data/serial-number          # 序列号
curl http://100.100.100.200/latest/meta-data/owner-account-id       # 所属阿里云账号 ID
curl http://100.100.100.200/latest/meta-data/image-id               # 镜像 ID
```

### 网络信息

```bash
curl http://100.100.100.200/latest/meta-data/mac                  # MAC 地址
curl http://100.100.100.200/latest/meta-data/vpc-id               # VPC ID
curl http://100.100.100.200/latest/meta-data/vswitch-id           # 交换机 ID
curl http://100.100.100.200/latest/meta-data/private-ipv4         # 私网 IP
curl http://100.100.100.200/latest/meta-data/public-ipv4          # 公网 IP
curl http://100.100.100.200/latest/meta-data/eipv4                # EIP 地址
curl http://100.100.100.200/latest/meta-data/network/interfaces/macs/<MAC>/vpc-id  # 指定网卡的 VPC
```

### 安全相关

```bash
curl http://100.100.100.200/latest/meta-data/ram/security-credentials/            # 已绑定的 RAM 角色名列表
curl http://100.100.100.200/latest/meta-data/ram/security-credentials/<ROLE_NAME> # 指定 RAM 角色的 STS 临时凭证
curl http://100.100.100.200/latest/meta-data/public-keys/                         # SSH 公钥列表（仅启动时绑定密钥对可用）
```

> 注：阿里云 ECS Metadata 不提供安全组列表或操作系统版本字段；查询安全组请使用 `aliyun ecs DescribeInstanceAttribute --InstanceId <实例ID>` 或 `aliyun ecs DescribeSecurityGroups`，查看系统版本请直接读取 `/etc/os-release`。

### 其他

```bash
curl http://100.100.100.200/latest/meta-data/dns-conf/nameservers # DNS 服务器
curl http://100.100.100.200/latest/meta-data/ntp-conf/ntp-servers # NTP 服务器
curl http://100.100.100.200/latest/meta-data/source-address       # 软件源镜像地址（yum/apt 源）
```

---

## 查看所有可用字段

```bash
curl http://100.100.100.200/latest/meta-data/
```

## 使用脚本获取

```bash
# V1（默认）
./scripts/get-metadata.sh instance-id

# IMDSv2
./scripts/get-metadata.sh --v2 instance-id
```

路径必须非空，且不能包含前导 `/`、`..`、空白或控制字符（含 C1 控制字符、Unicode 空白与非法 UTF-8）、`?`、`#`、`%`、反斜杠或 curl 通配符 `[`、`]`、`{`、`}`；否则脚本在调用 `curl` 前以退出码 2 拒绝。脚本调用 `curl` 时始终传入 `-g`（`--globoff`），因此 `METADATA_BASE` 或 `TOKEN_URL` 中的通配符字符也按字面处理。

```bash
# 路径中的通配符字符会在请求前被拒绝
./scripts/get-metadata.sh 'foo[1-2]'   # exit 2: Invalid metadata path
```

脚本调用 `curl` 时始终使用 `--noproxy '*'` 绕过环境代理并限制连接/总超时（`CONNECT_TIMEOUT` 默认 `2`、`MAX_TIME` 默认 `5`，均须为正整数），会自动去除 `METADATA_BASE` 末尾 `/`（为空时退出码 2）；`METADATA_BASE` 必须是 `http://` 或 `https://` URL，选项形式、空白/控制字符（含 C1 控制字符、Unicode 空白与非法 UTF-8）、反斜杠以及 `?`/`#` 会在调用 `curl` 前以退出码 2 拒绝，URL 始终位于 `--` 之后；`--v2` 模式还会校验 `TOKEN_URL` 为 `http://` 或 `https://` URL（V1 忽略未使用的 `TOKEN_URL`）并校验 `TOKEN_TTL` 为 `1`–`21600` 的整数，若 token 请求失败或未取得有效单行 token（响应在行尾换行之外还含多余换行、空行、NUL 字节、C1 控制字符、Unicode 空白或非法 UTF-8 时同样视为无效），则打印 `Failed to obtain valid IMDSv2 token` 并以退出码 1 失败且不降级为 V1。

---

## IMDSv2（更安全的访问方式）

阿里云支持 IMDSv2，需要先生成 token：

```bash
# 第一步：获取 token
TOKEN=$(curl -X PUT "http://100.100.100.200/latest/api/token" \
  -H "X-aliyun-ecs-metadata-token-ttl-seconds: 21600")

# 第二步：使用 token 访问 metadata
curl -H "X-aliyun-ecs-metadata-token: $TOKEN" \
  http://100.100.100.200/latest/meta-data/instance-id
```

---

## Metadata 服务特点

| 特性 | 说明 |
|------|------|
| 仅实例内访问 | 只能从 ECS 实例内部访问，外部无法访问 |
| 无需认证 | V1 模式无需任何凭证 |
| 实时性 | 数据随实例状态实时更新 |
| 只读 | 只能读取，不能修改 |
| 本地服务 | 不产生公网流量 |

---

## 典型使用场景

### 1. 脚本自动获取实例信息

```bash
INSTANCE_ID=$(curl -s http://100.100.100.200/latest/meta-data/instance-id)
echo "Running on instance: $INSTANCE_ID"
```

### 2. 根据实例规格动态配置

```bash
INSTANCE_TYPE=$(curl -s http://100.100.100.200/latest/meta-data/instance/instance-type)
case $INSTANCE_TYPE in
  *large*) WORKERS=4 ;;
  *xlarge*) WORKERS=8 ;;
esac
```

### 3. 获取 RAM 角色临时凭证

```bash
ROLE_NAME=$(curl -fsS --noproxy 100.100.100.200 --connect-timeout 2 --max-time 5 \
  http://100.100.100.200/latest/meta-data/ram/security-credentials/) &&
ROLE_NAME=$(printf '%s\n' "$ROLE_NAME" | tr -d '\r' | head -n 1) &&
[ -n "$ROLE_NAME" ] &&
curl -fsS --noproxy 100.100.100.200 --connect-timeout 2 --max-time 5 \
  "http://100.100.100.200/latest/meta-data/ram/security-credentials/$ROLE_NAME"
```

> 若实例仅允许 IMDSv2 加固模式，可先使用 `./scripts/get-metadata.sh --v2 ram/security-credentials/` 获取角色名，再查询 `ram/security-credentials/<ROLE_NAME>`。

---

## 安全建议

- 优先使用 IMDSv2（需要 token），防止 SSRF 攻击
- 通过 MetadataOptions 控制 token 跳转限制
- 定期审计实例的 Metadata 访问配置
