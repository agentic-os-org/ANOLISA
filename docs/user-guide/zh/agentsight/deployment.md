# AgentSight 部署

[English](../../en/agentsight/deployment.md)

AgentSight 由两个工作进程组成：`agentsight trace`（eBPF 采集，需要 root）和 `agentsight serve`
（API + Dashboard）。下面每种部署形态，本质上都是「用不同方式把这两个进程拉起来」。

## 前置条件

| 条件 | 要求 |
|---|---|
| 操作系统 | Linux x86_64 或 ARM64（raw 包） |
| 内核 | >= 5.8 且开启 BTF（`/sys/kernel/btf/vmlinux` 必须存在） |
| 权限 | root，或 `CAP_BPF` + `CAP_PERFMON` |
| 构建工具链（仅源码构建） | Rust >= 1.80、clang/llvm >= 15、libbpf >= 0.8，前端需要 Node.js |

clang 14 及更早版本会把 eBPF verifier 需要的长度钳制优化掉，导致 `sslsniff`、`tcpsniff` 无法加载。
源码构建请使用 clang 15+。

ARM64 包及 CLI 验证不代表已完成特定内核上的 eBPF 兼容性验证。

## 安装包 + systemd（推荐）

```bash
sudo anolisa install agentsight        # 或：sudo yum install agentsight
sudo systemctl enable --now agentsight.service
```

会安装两个 unit：

| Unit | 职责 |
|---|---|
| `agentsight.service` | 运行 `/usr/bin/agentsight-start`，由它守护 `agentsight trace` 和 `agentsight serve --host 0.0.0.0` |
| `agentsight-enforcer.service` | 可选的 ActPlane 拦截守护进程；主 unit 会请求启动它，风险拦截页面依赖它 |

Linux 7.0.x 的内核校验器可能拒绝加载 enforcer 的 eBPF 程序，因此随包安装的启动脚本会跳过 enforcer，
`trace` 和 `serve` 仍正常启动。此模式不提供依赖 enforcer 的安全审计或拦截。直接用 systemd 启动 enforcer
也会被跳过，并在日志中说明原因；启动命令成功不代表 enforcer 正在运行。其他内核版本的默认功能和启动顺序不变。
enforcer 真正启动失败时，5 分钟内最多尝试启动 3 次；此限制不适用于观测服务。

安装包 unit 自带的保障：

- `Restart=always`、`RestartSec=10`，且不限制启动次数，因此反复崩溃或被 OOM 杀掉都不会让主机永久失去观测。
  代价是显式的：完全起不来的服务会每 10 秒重试一次并在 journal 里持续报错，而不是静默消失；
- `OOMPolicy=continue`，单个工作进程被 OOM 杀掉不会拖垮整个 unit —— 守护脚本会停掉另一个工作进程并退出，
  再由 `Restart=always` 把两者拉起。该指令需要 systemd 243+；更老的版本（Anolis 8 / systemd 239）会打一条
  unknown-key 警告并忽略它，退回到停掉 unit 的默认行为，而这种情况 `Restart=always` 同样能恢复；
- `CPUQuota=30%`、`MemoryMax=350M`，按默认 `runtime_limits` 估算；
- `UMask=0077`，`/var/log/sysak/.agentsight` 下的数据仅 root 可读；
- `systemctl reload` 发送 `SIGHUP`，守护脚本会重启两个工作进程以重新读取 `config.json`，无需整体重启。

```bash
systemctl status agentsight.service
journalctl -u agentsight.service -n 50 --no-pager
sudo systemctl reload agentsight.service     # 改完 config.json 之后
```

由于该 unit 把 Dashboard 绑定在 `0.0.0.0`，把主机暴露到不可信网络前，请先在防火墙或云安全组限制
TCP 7396。

### 启用系统层文件防误删

本节不适用于 Linux 7.0.x，这些内核上的随包启动脚本不会启动 enforcer。

安装包的 enforcer unit 默认设置 `ACTPLANE_PINNED_PROFILE=credential-exfiltration`，
保留凭证到网络的阻断能力，但不预留文件防误删所需的 write-rule hook。
因此即使 BPF-LSM 已开启，`ready=true` 也不等于 `capabilities.file_delete_guard=true`。
防误删不可用时，enforcer 启动日志会明确提示当前请求的 profile 与启用条件；
SecCore 仍会以 `AGENTSIGHT_FILE_DELETE_GUARD_UNAVAILABLE` 拒绝 Apply，不会静默放行。

仅在独立的 cgroup 文件防护实例中，可用 `ACTPLANE_PINNED_PROFILE=cgroup-only`
跳过 PID 引擎及其 BPF Map，并提供私有的 `AGENTSIGHT_CGROUP_CONFIG`。
用 `--no-default-features --features cgroup-file-guard` 构建 `agentsight-enforcer`
可以从二进制中移除 PID 对象，此构建只支持 cgroup-only 模式。
按 `actplane,cgroup-file-guard` 构建也可启用该模式。此模式保留 holder 和 worker。
如需 PID 策略或凭证到网络的阻断，请保留独立服务。

如需缩小 `agentsight-enforcer` 二进制体积，可在 Cargo 构建命令中将
`--release` 换成 `--profile enforcer-compact`，保留原有的 feature 选择。
默认产物路径为 `target/enforcer-compact/agentsight-enforcer`。
链接时优化可能增加构建耗时。

启用前确认 `/sys/kernel/security/lsm` 包含 `bpf`。enforcer 与目标进程可以共享宿主初始
PID namespace，也可以共享容器默认 PID namespace；同一容器内的目标无需设置 `hostPID: true` /
`--pid=host`。`agent-file-guard` 提供文件防护 hook，但切换后不再提供
`credential-exfiltration` 的凭证到网络阻断。
不能把这两种 profile 当作可同时启用的开关。请先安排维护窗口并保留原绑定配置：
切换 profile 会重建不兼容的 pinned 引擎，重启也会清理运行时绑定，期间保护有空窗。

```bash
sudo systemctl edit agentsight-enforcer.service
```

在 drop-in 中保存：

```ini
[Service]
Environment=ACTPLANE_PINNED_PROFILE=agent-file-guard
```

```bash
sudo systemctl daemon-reload
sudo systemctl restart agentsight-enforcer.service
sudo journalctl -u agentsight-enforcer.service -n 50 --no-pager

# 本机 loopback GET 健康检查无需令牌，不会 Apply 策略
curl --fail --silent --show-error \
  http://127.0.0.1:7396/api/enforcement/health
```

此免令牌示例仅适用于 loopback GET。远程请求和策略写操作仍需现有的
[Dashboard 认证](data-and-storage.md)凭据。

确认 `ready=true` 且 `capabilities.file_delete_guard=true` 后，再由 SecCore 重新 Apply 防误删绑定。
若仍为 false，检查 BPF-LSM、所选 profile 和引擎加载日志，不要绕过能力门控。
`/run/agentsight/enforcer.sock` 使用内部版本化协议，不是供 `curl --unix-socket` 调用的 HTTP socket。
回滚时把同一 drop-in 的 profile 改回 `credential-exfiltration`，重启 enforcer，并重新 Apply 原有绑定。
仅重启 enforcer 无需停止 AgentSight 的采集或 Dashboard 服务。

### 恢复 5.15 之前内核的崩溃 tracepoint holder

在 5.15 之前的内核上，安装引擎的 enforcer 会保持 tracepoint 挂载，并在 ActPlane pin root
（默认为 `/sys/fs/bpf/actplane/v1`）下固定 `tp_holder_<kernel-pid>_<start>` marker。
崩溃后，从嵌套或容器默认 PID namespace 重启时，可能无法确认该 holder 是否仍存活。
此时启动会失败并给出恢复指引，同时保持 pin root 不变；不可见的 holder 绝不会被自动视为 stale。

请从宿主机或旧 enforcer 原先所在的 PID namespace 停止该进程，并确认旧 holder 已退出。
只有确认不存在任何存活 holder 后，才能手动清理失效的 ActPlane pin root（或
`ACTPLANE_BPF_PIN_ROOT` 配置的路径），然后重启 enforcer，并重新检查健康状态和启动日志。
绝不能仅因当前容器看不到 marker 中的进程，就清理共享的 pin root。

## 前台运行（排查用）

同一时间只应有一个 tracer，所以先停服务：

```bash
sudo systemctl stop agentsight.service

# 终端 1
sudo agentsight trace -v

# 终端 2
sudo agentsight serve
```

排查完用 `sudo systemctl start agentsight.service` 恢复。

## 源码构建

```bash
cd src/agentsight

# Anolis / Alibaba Cloud Linux / CentOS / RHEL
sudo yum install -y openssl-devel elfutils-libelf-devel perl-IPC-Cmd libbpf-devel clang llvm bpftool

make build-all          # Dashboard 前端 + agentsight + agentsight-enforcer
sudo ./target/release/agentsight trace &
sudo ./target/release/agentsight serve --host 0.0.0.0
```

采集与分析可以直接在源码目录中运行。风险拦截还需要单独运行 enforcer 守护进程，
构建完成并不代表它已经启动。

### 将源码构建安装为服务

如果需要安装已构建的运行时并改用 systemd 管理：

```bash
sudo make install-core
sudo systemctl daemon-reload
sudo systemctl enable --now agentsight.service
```

## 容器与 Sidecar

### 会话文件防护预览

会话防护默认关闭。`AGENTSIGHT_SESSION_ENABLED` 未设置、为空、为 `0` 或 `false` 时，PID 和 cgroup 防护沿用原有行为。
此时若环境中存在 `AGENTSIGHT_SESSION_CONFIG` 或 `AGENTSIGHT_SESSION_BOOTSTRAP_FD`，守护进程会记录警告并忽略这两项配置。

启用时，从源码构建 `agentsight-enforcer` 并指定 `--no-default-features --features actplane,cgroup-session-guard`，
在 holder 上设置 `AGENTSIGHT_SESSION_ENABLED=1` 或 `true`。已使用预览版的部署也需要补上这个开关。
其他非空值会导致启动失败。开启后，缺少编译能力、容器配置或会话配置都会导致启动失败。
为 holder 提供私有的 `AGENTSIGHT_CGROUP_CONFIG` 和仅属主可读写的 `AGENTSIGHT_SESSION_CONFIG`。
只向目标 Runtime 共享载体套接字。直连时设置 `runtime_uid` 和绝对路径 `carrier_socket`。
AW 映射收到的文件描述符，并通过同一个 Unix 套接字确认接收。

单 Runtime 的 AW SDK 应用可在会话配置中添加 `aw_socket`、`aw_target` 和 `managed_directories`，省去 `instances` 和 `register_instance`。
先启动专用 AW Service，将私有 `aw.sock` 单独绑定挂载到 holder 控制的目录。
AW Service 与应用必须同 UID、同 PID 命名空间，且只允许可信 Runtime 登记为该应用。
holder 与 AW 的 UID 不同时，需允许子进程清空附加组并切换 GID、UID。
应用应直接运行在已登记的 cgroup v1 memory 根中。AW 重启后需重新挂载并重建 holder。
无法保证应用准入时，继续使用 `instances` 提供可信进程证明，并调用 `register_instance`。

请检查每份策略的 `coverage_ready`。会话规则在容器基线之上增加限制。有有效标记、未配置会话策略的请求仍受基线约束。
holder 在 `mmap` 时检查文件映射，在 `mprotect` 时检查新申请的权限，包括共享映射的写权限。
策略变更无法撤销已有映射已经获得的权限。

Runtime 重启后必须重新登记。如果 holder 已预留 Runtime 身份，后续登记步骤失败，重试可能因身份仍被占用而失败。
请暂停业务，重启 holder，恢复容器基线和会话策略，确认 `coverage_ready` 后再恢复业务。

eBPF 探针需要默认容器配置不会授予的能力：

```bash
docker run --cap-add CAP_BPF --cap-add CAP_PERFMON \
  -v /sys/kernel/btf:/sys/kernel/btf:ro \
  -p 7396:7396 <image>
```

ANOLISA 的容器入口脚本（`distribution/docker/docker-entrypoint.sh`）已经按这个规则处理：先检查是否有
`cap_bpf`/`cap_sys_admin`，有就启动 `agentsight-start`，没有则打印需要补上的 `docker run` 参数，而不是
静默失败。

在仍把 BPF map 计入 `RLIMIT_MEMLOCK` 的内核上（5.11 之前的内核，以及 Alibaba Cloud Linux 5.10 等厂商
5.10 内核），容器默认的 64 KiB 远远不够，探针创建会以 `EPERM` 失败。`agentsight trace` 持有
`CAP_SYS_RESOURCE` 时会自行调高该上限，因此请追加 `--cap-add CAP_SYS_RESOURCE`（Kubernetes 中为
`SYS_RESOURCE`），或以 `--ulimit memlock=-1` 启动容器。两者都做不到时，探针创建的报错会写明当前生效的
上限和上述处理办法。

做 Kubernetes Sidecar 时，同样是三件事：

1. 能力——`securityContext.capabilities.add: ["BPF", "PERFMON"]`（在上述按 memlock 记账的内核上再加
   `SYS_RESOURCE`）；不支持细粒度 eBPF 能力的平台上使用 `privileged: true`；
2. 可见性——Sidecar 需与 Agent 容器共享 PID 命名空间（`shareProcessNamespace: true`），才能看到 Agent
   进程并挂载 uprobe；
3. BTF——以只读方式挂载宿主机的 `/sys/kernel/btf`。

**持久化（必须）**：`/var/log/sysak/.agentsight` 必须挂卷，否则容器每次重启都会清空全部观测数据——
可写层随容器重建而丢弃（`kubectl exec ... pkill`、OOM、镜像升级、节点漂移都会触发）。主机观测数据推荐
`hostPath`；PVC 仅在确实需要跨节点迁移时使用（注意数据随 Pod 生命周期走，Pod 删除即丢失）；
`emptyDir` 只能扛住容器重启，Pod 重建仍会丢失。

```yaml
# sidecar 参考形态（节选）
volumes:
  - name: agentsight-data
    hostPath:
      path: /var/log/sysak/.agentsight
      type: DirectoryOrCreate
containers:
  - name: agentsight
    # ...capabilities / shareProcessNamespace 见上
    volumeMounts:
      - name: agentsight-data
        mountPath: /var/log/sysak/.agentsight
```

> 权限注意：库里含完整 prompt 与回答。`DirectoryOrCreate` 创建的目录是 root 0755，且 sidecar 没有
> 打包 systemd 服务的 `UMask=0077`。生产部署前请预建目录并 `chmod 700`（或用 initContainer 收紧权限），
> 避免主机上其他用户读到对话内容。

Dashboard 端口建议只在集群内可达，通过 Service 或端口转发访问，而不是把 7396 直接暴露到公网。

## Kubernetes DaemonSet（节点级）

DaemonSet 让每个节点各跑一个 AgentSight Pod，观测该节点上的所有 Agent 进程——上面的 Sidecar
形态只看单个 Pod，本形态看整台机器。清单位于 `src/agentsight/packaging/k8s/daemonset.yaml`；
用 `src/agentsight/packaging/docker/Dockerfile` 构建镜像并推送到你的镜像仓库后，相应修改清单中
的 `image:` 字段。

工作原理：`hostPID: true` 使 Pod 进入宿主 PID 命名空间，探针在宿主范围挂载（uprobe 按 inode
注册，其他 Pod 里的 Agent 二进制同样覆盖），而 PID 归属保持正确——AgentSight 按观察者命名空间
上报 PID。

```bash
kubectl apply -f src/agentsight/packaging/k8s/daemonset.yaml
kubectl -n agentsight rollout status ds/agentsight
kubectl -n agentsight port-forward ds/agentsight 7396:7396   # 然后打开 http://localhost:7396
```

清单申请了 `BPF` + `PERFMON` + `SYS_PTRACE` + `SYS_RESOURCE` 权能（`SYS_PTRACE` 用于读取其他 uid 进程的
`/proc/<pid>/maps`——目标进程一旦转为 non-dumpable，缺它会被静默跳过；`SYS_RESOURCE` 用于在按 memlock
记账的内核上调高 `RLIMIT_MEMLOCK`），只读挂载宿主
`/sys/kernel/btf`，数据持久化到 hostPath `/var/log/sysak`；资源限制与安装包的 systemd unit
对齐（300m CPU / 350Mi 内存）。它不访问 Kubernetes API，因此无需 RBAC。Pod 内只运行 trace 与
serve 两个 worker（`agentsight-start`），因此该形态下 Risk Enforcement 页面无数据。如需覆盖
`config.json`，先用随包默认配置创建 `agentsight-config` ConfigMap，再解开清单中标注的注释块。

免 hostPID 形态（改为 bind 挂载宿主 procfs）计划在 procfs-root 工作落地后提供，目前尚不可
用——在此之前请保持 `hostPID: true`。

## macOS

macOS 构建不含 eBPF，支持以下命令。

| 命令 | 在 macOS 上的行为 |
|---|---|
| `agentsight trace` | 按配置采集进程资源，并扫描本地 Agent JSONL 会话文件，转换为 ATIF v1.7 存入 `trajectories.db` |
| `agentsight serve` | 基于该数据库提供 Dashboard 与轨迹查看 |
| `agentsight check-writes` | 检查本地文件是否重复清零并回填 |

```bash
cd src/agentsight && make build-mac
./target/release/agentsight trace     # 终端 1
./target/release/agentsight serve     # 终端 2
```

trace 和 serve 使用同一份 `--config` 即可启用资源监测，Token/审计/中断类命令在 macOS 上不存在。

## 升级

```bash
sudo systemctl stop agentsight.service
sudo yum update agentsight            # 或：sudo anolisa install agentsight
sudo systemctl start agentsight.service
agentsight --version
```

RPM 会保留你的 `/etc/agentsight/config.json`（`%config(noreplace)`）。如果新版本提升了
`schema_version`，AgentSight 会在下次启动时把你的文件复制为 `config.json.bak.<unix秒>`，并写入合并后的
配置：以当前默认配置为底、叠加你设置过的顶层键，因此自定义 Agent 规则能在升级后保留。数据库可直接沿用，
无需迁移步骤。

## 卸载

```bash
sudo systemctl disable --now agentsight.service
sudo yum remove agentsight             # 或：sudo anolisa uninstall agentsight

# 可选：清掉采集到的数据
sudo rm -rf /var/log/sysak/.agentsight
```

## 加固清单

| 项目 | 建议 |
|---|---|
| Dashboard 暴露面 | 尽量保持 `--host 127.0.0.1`；否则用防火墙限制 TCP 7396 |
| 认证 | 保持 `server.auth.enabled` 为 `true`；令牌文件为 `0600` 且属 root |
| 数据目录 | 保持安装时的私有 umask——采集到的提示词与回答都在这里 |
| 日志导出 | 除非外部采集器确实需要，`runtime.sls_logtail_path` 保持为空 |
| 资源上限 | 自定义 unit 时请沿用安装包的 `CPUQuota`/`MemoryMax` |

## 相关页面

- [快速开始](index.md)——第一次运行
- [配置](configuration.md)——装好之后改什么
- [排查](troubleshooting.md)——探针加载失败、没有数据
