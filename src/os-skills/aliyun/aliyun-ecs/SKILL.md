---
name: aliyun-ecs
version: 1.0.0
description: 通过aliyun命令行管理阿里云弹性计算服务(ECS)。用于查询或创建实例、启动/停止/重启实例、管理磁盘/快照/镜像/安全组/密钥对/弹性网卡、查询状态以及故障排查等工作流。
layer: application
lifecycle: operations
---

# 阿里云ECS管理

## 前置准备

### 1. 安装阿里云CLI

先运行 `command -v aliyun`。如果已安装，直接检查版本。未安装时，查看 `/etc/os-release`，按系统选择一种安装方式。

**RPM 版**：运行 `command -v dnf || command -v yum` 查找包管理器。若软件源提供 `aliyun-cli`，以 root 身份选择一条安装命令。

- 有 `dnf` 时，用 `dnf info aliyun-cli` 查询，用 `dnf install aliyun-cli -y` 安装。
- 只有 `yum` 时，用 `yum info aliyun-cli` 查询，用 `yum install aliyun-cli -y` 安装。

**官方安装包**：Debian 和 Ubuntu 使用[阿里云 CLI v3.7.1](https://github.com/aliyun/aliyun-cli/releases/tag/v3.7.1)。RPM 系统缺少包管理器或软件源未提供该包时，也可使用此方法。
在空目录中以普通用户身份执行以下命令。先按架构核对发布页提供的 SHA-256，校验通过后再解压并用 `sudo` 安装。

```bash
(
  case "$(uname -m)" in
    x86_64)
      arch=amd64
      sha256=4bd76de4479db07d50c7811b9c20b1b4f4057673e9a7b9f409fe7d51c20562ac
      ;;
    aarch64|arm64)
      arch=arm64
      sha256=4d530a2e6a8f55ecdde5734569f6225b7878ab727bfbfda34bb9d66a2f4d3e8e
      ;;
    *) echo "不支持此架构" >&2; exit 1 ;;
  esac
  url="https://github.com/aliyun/aliyun-cli/releases/download/v3.7.1"
  curl -fsSL "$url/aliyun-cli-linux-3.7.1-$arch.tgz" -o aliyun-cli.tgz &&
  printf '%s  aliyun-cli.tgz\n' "$sha256" | sha256sum -c - &&
  tar -xzf aliyun-cli.tgz aliyun &&
  sudo install -m 0755 aliyun /usr/local/bin/aliyun
)
```

任一步骤失败时，停止安装并报告错误。安装成功后运行 `aliyun version`。确认版本号符合预期后，再配置认证。

### 2. 配置认证

首次使用或命令报错时需要配置认证。

**根据你的使用场景选择认证模式：**

| 使用场景 | 推荐模式 | 配置命令 |
|----------|----------|----------|
| **在ECS实例内执行** | EcsRamRole（最推荐） | `aliyun configure set --mode EcsRamRole --ram-role-name <RAM角色名> --region <地域ID>` |
| **本地开发/测试** | AK | `aliyun configure set --mode AK --access-key-id <AK> --access-key-secret <SK> --region <地域ID>` |
| **本地交互式操作** | OAuth | `aliyun configure --mode OAuth` |
| **跨账号/精细化权限** | RamRoleArn | `aliyun configure set --mode RamRoleArn --access-key-id <AK> --access-key-secret <SK> --ram-role-arn <角色ARN> --role-session-name <会话名> --region <地域ID>` |

**快速配置示例：**

```bash
# 交互式配置（推荐新手使用）
aliyun configure

# 或非交互式直接配置（以 EcsRamRole 为例，其他模式按上表补充认证参数）
aliyun configure set --mode EcsRamRole --ram-role-name <RAM角色名> --region <地域ID>
```

> **安全建议**：优先使用临时凭证（EcsRamRole、RamRoleArn、OAuth），避免使用长期AccessKey。详细认证方式说明及优先级建议请参考 [authentication.md](references/authentication.md)

### 3. 获取实例元数据（ECS实例内）

在ECS实例内部，无需任何认证即可通过Metadata服务获取当前实例的元数据信息：

```bash
# 获取实例ID
INSTANCE_ID=$(curl -s http://100.100.100.200/latest/meta-data/instance-id)

# 获取地域ID
REGION_ID=$(curl -s http://100.100.100.200/latest/meta-data/region-id)

# 获取实例规格
INSTANCE_TYPE=$(curl -s http://100.100.100.200/latest/meta-data/instance/instance-type)
```

> 更多Metadata字段及使用方法请参考 [metadata-api.md](references/metadata-api.md)；脚本 `scripts/get-metadata.sh` 支持 V1 和 IMDSv2（直连绕过环境代理并设置连接/总超时，IMDSv2 校验 `TOKEN_TTL`，token 请求失败或未获有效 token 时打印 `Failed to obtain valid IMDSv2 token` 并以退出码 1 失败、不降级 V1），并在调用 `curl` 前拒绝空路径、前导 `/`、`..`、空白/控制字符（含 C1 控制字符、Unicode 空白与非法 UTF-8）、`?`、`#`、`%`、反斜杠和 curl 通配符 `[`、`]`、`{`、`}`；`METADATA_BASE` 必须是 `http://` 或 `https://` URL，选项形式、空白/控制字符（含 C1 控制字符、Unicode 空白与非法 UTF-8）、反斜杠以及 `?`/`#` 会在调用 `curl` 前以退出码 2 拒绝；`--v2` 模式同样校验 `TOKEN_URL`，并拒绝含 NUL 字节、C1 控制字符、Unicode 空白或非法 UTF-8 的 token，V1 模式忽略未使用的 `TOKEN_URL`；调用 `curl` 时始终传入 `-g`（`--globoff`），并把 URL 放在 `--` 之后。

## 常用操作

### 实例管理

| 操作 | 命令示例 |
|------|----------|
| 查询实例列表 | `aliyun ecs DescribeInstances` |
| 查询实例详情 | `aliyun ecs DescribeInstanceAttribute --InstanceId <实例ID>` |
| 查询实例状态 | `aliyun ecs DescribeInstanceStatus` |
| 创建实例 | `aliyun ecs RunInstances --ImageId <镜像ID> --InstanceType <规格> --RegionId <地域>` |
| 启动实例 | `aliyun ecs StartInstance --InstanceId <实例ID>` |
| 停止实例 | `aliyun ecs StopInstance --InstanceId <实例ID>` |
| 重启实例 | `aliyun ecs RebootInstance --InstanceId <实例ID>` |
| 释放实例 | `aliyun ecs DeleteInstance --InstanceId <实例ID>` |

### 磁盘管理

| 操作 | 命令示例 |
|------|----------|
| 查询磁盘列表 | `aliyun ecs DescribeDisks` |
| 创建磁盘 | `aliyun ecs CreateDisk --RegionId <地域> --ZoneId <可用区> --Size <大小GB>` |
| 挂载磁盘 | `aliyun ecs AttachDisk --InstanceId <实例ID> --DiskId <磁盘ID>` |
| 卸载磁盘 | `aliyun ecs DetachDisk --InstanceId <实例ID> --DiskId <磁盘ID>` |
| 离线扩容磁盘 | `aliyun ecs ResizeDisk --DiskId <磁盘ID> --NewSize <新大小GB>` |
| 在线扩容磁盘 | `aliyun ecs ResizeDisk --DiskId <磁盘ID> --NewSize <新大小GB> --Type online` |
| 删除磁盘 | `aliyun ecs DeleteDisk --DiskId <磁盘ID>` |

### 快照管理

| 操作 | 命令示例 |
|------|----------|
| 查询快照列表 | `aliyun ecs DescribeSnapshots` |
| 创建快照 | `aliyun ecs CreateSnapshot --DiskId <磁盘ID>` |
| 删除快照 | `aliyun ecs DeleteSnapshot --SnapshotId <快照ID>` |
| 回滚磁盘 | `aliyun ecs ResetDisk --DiskId <磁盘ID> --SnapshotId <快照ID>` |

### 镜像管理

| 操作 | 命令示例 |
|------|----------|
| 查询镜像列表 | `aliyun ecs DescribeImages` |
| 创建自定义镜像 | `aliyun ecs CreateImage --InstanceId <实例ID>` |
| 删除镜像 | `aliyun ecs DeleteImage --ImageId <镜像ID>` |
| 复制镜像 | `aliyun ecs CopyImage --ImageId <镜像ID> --DestinationRegionId <目标地域>` |

### 安全组管理

| 操作 | 命令示例 |
|------|----------|
| 查询安全组列表 | `aliyun ecs DescribeSecurityGroups` |
| 查询安全组规则 | `aliyun ecs DescribeSecurityGroupAttribute --SecurityGroupId <安全组ID>` |
| 创建安全组 | `aliyun ecs CreateSecurityGroup --RegionId <地域>` |
| 添加入方向规则 | `aliyun ecs AuthorizeSecurityGroup --SecurityGroupId <安全组ID> --IpProtocol tcp --PortRange 22/22 --SourceCidrIp 0.0.0.0/0` |
| 添加出方向规则 | `aliyun ecs AuthorizeSecurityGroupEgress --SecurityGroupId <安全组ID> --IpProtocol tcp --PortRange 80/80 --DestCidrIp 0.0.0.0/0` |
| 删除安全组 | `aliyun ecs DeleteSecurityGroup --SecurityGroupId <安全组ID>` |

### 密钥对管理

| 操作 | 命令示例 |
|------|----------|
| 查询密钥对列表 | `aliyun ecs DescribeKeyPairs` |
| 创建密钥对 | `aliyun ecs CreateKeyPair --KeyPairName <密钥对名称> --RegionId <地域>` |
| 导入密钥对 | `aliyun ecs ImportKeyPair --KeyPairName <密钥对名称> --PublicKeyBody <公钥内容>` |
| 绑定密钥对 | `aliyun ecs AttachKeyPair --InstanceIds '["<实例ID>"]' --KeyPairName <密钥对名称>` |
| 解绑密钥对 | `aliyun ecs DetachKeyPair --InstanceIds '["<实例ID>"]' --KeyPairName <密钥对名称>` |
| 删除密钥对 | `aliyun ecs DeleteKeyPairs --KeyPairNames '["<密钥对名称>"]'` |

### 弹性网卡管理

| 操作 | 命令示例 |
|------|----------|
| 查询弹性网卡列表 | `aliyun ecs DescribeNetworkInterfaces` |
| 创建弹性网卡 | `aliyun ecs CreateNetworkInterface --RegionId <地域> --VSwitchId <交换机ID> --SecurityGroupId <安全组ID>` |
| 挂载弹性网卡 | `aliyun ecs AttachNetworkInterface --NetworkInterfaceId <网卡ID> --InstanceId <实例ID>` |
| 卸载弹性网卡 | `aliyun ecs DetachNetworkInterface --NetworkInterfaceId <网卡ID> --InstanceId <实例ID>` |
| 删除弹性网卡 | `aliyun ecs DeleteNetworkInterface --NetworkInterfaceId <网卡ID>` |

### 地域与可用区

| 操作 | 命令示例 |
|------|----------|
| 查询地域列表 | `aliyun ecs DescribeRegions` |
| 查询可用区列表 | `aliyun ecs DescribeZones --RegionId <地域ID>` |

### 实例规格

| 操作 | 命令示例 |
|------|----------|
| 查询实例规格族 | `aliyun ecs DescribeInstanceTypeFamilies` |
| 查询实例规格详情 | `aliyun ecs DescribeInstanceTypes` |

## 高级用法

以下示例中的 `REGION_ID` 取自 Metadata 服务的当前实例地域（见上文「元数据信息」章节）。注意 `aliyun` CLI 需要已配置默认地域（`aliyun configure set --region "$REGION_ID"`），或在每条命令中携带全局 `--region "$REGION_ID"`，否则会报 `region can't be empty`。

### 使用过滤器

```bash
# 按状态过滤实例
aliyun ecs DescribeInstances --RegionId "$REGION_ID" --Status Running

# 按标签过滤
aliyun ecs DescribeInstances --RegionId "$REGION_ID" --Tag.1.Key Environment --Tag.1.Value Production
```

### 分页查询

```bash
# 分页查询，每页10条，查询第1页
aliyun ecs DescribeInstances --RegionId "$REGION_ID" --PageSize 10 --PageNumber 1
```

### 输出格式

```bash
# JSON格式输出（默认，无需额外参数）
aliyun ecs DescribeInstances --RegionId "$REGION_ID"

# 表格格式输出：--output 用于筛选字段并渲染表格，cols 必填，rows 用 JMESPath 指定数据数组
aliyun ecs DescribeInstances --RegionId "$REGION_ID" \
    --output cols=InstanceId,Status rows=Instances.Instance[]
```

> **注意**：`--output` 不接受 `json`、`table` 这类取值，写成 `--output json` 会在发起请求前直接失败：
> `ERROR: bad flag format --output with field cols= required`。
> 支持的字段：`cols`（必填，逗号分隔的字段名，同时作为表头）、`rows`（可选，JMESPath 数组表达式，
> 嵌套响应通常需要指定）、`num=true`（可选，额外输出从 0 开始的序号列）。

## 执行前检查

**重要**：示例命令仅展示基本用法。执行前请评估：

1. 示例参数是否满足实际需求？
2. 是否需要额外参数（如标签、安全组、资源组等）？
3. 不确定时，**必须先查看帮助**：

```bash
aliyun ecs <API名称> --help
```

**以下场景必须查看帮助：**
- 创建资源（RunInstances、CreateDisk、CreateSecurityGroup 等）
- 修改配置（ResizeDisk、ModifyInstanceAttribute 等）
- 涉及安全/网络的规则设置（AuthorizeSecurityGroup 等）

---

## 获取帮助

### 查询API列表

```bash
aliyun ecs --help
```

### 查询具体API参数

```bash
aliyun ecs <API名称> --help

# 示例
aliyun ecs DescribeInstances --help
aliyun ecs RunInstances --help
```

## 常用API速查

### 实例生命周期
- `CreateInstance` - 创建实例
- `RunInstances` - 批量创建实例
- `StartInstance` - 启动实例
- `StopInstance` - 停止实例
- `RebootInstance` - 重启实例
- `DeleteInstance` - 释放实例
- `DescribeInstances` - 查询实例详情
- `DescribeInstanceStatus` - 查询实例状态

### 磁盘与存储
- `CreateDisk` - 创建磁盘
- `AttachDisk` - 挂载磁盘
- `DetachDisk` - 卸载磁盘
- `DeleteDisk` - 删除磁盘
- `ResizeDisk` - 扩容磁盘
- `DescribeDisks` - 查询磁盘列表

### 快照与镜像
- `CreateSnapshot` - 创建快照
- `DeleteSnapshot` - 删除快照
- `DescribeSnapshots` - 查询快照列表
- `CreateImage` - 创建镜像
- `DeleteImage` - 删除镜像
- `DescribeImages` - 查询镜像列表

### 网络与安全
- `CreateSecurityGroup` - 创建安全组
- `AuthorizeSecurityGroup` - 添加安全组入方向规则
- `AuthorizeSecurityGroupEgress` - 添加安全组出方向规则
- `DescribeSecurityGroups` - 查询安全组列表
- `CreateNetworkInterface` - 创建弹性网卡
- `AttachNetworkInterface` - 挂载弹性网卡

### 密钥与访问
- `CreateKeyPair` - 创建密钥对
- `ImportKeyPair` - 导入密钥对
- `AttachKeyPair` - 绑定密钥对
- `DetachKeyPair` - 解绑密钥对
- `DescribeKeyPairs` - 查询密钥对列表
