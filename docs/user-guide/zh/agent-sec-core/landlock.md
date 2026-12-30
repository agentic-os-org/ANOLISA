# 使用独立 Landlock CLI

[English](../../en/agent-sec-core/landlock.md)

用 `agent-sec-cli landlock` 检查 Linux 环境，也可以在启动命令前安装 Cedar 文件策略。
独立启动器通过 Landlock 约束目标命令及其子进程。[沙箱命令](sandbox.md)中的
`sandbox run --landlock` 用于给现有沙箱叠加内核写入限制。

## 运行要求

使用 [Linux Rust V2 源码构建](../getting-started/building.md)，并确认
`agent-sec-cli landlock --help` 列出了 `--probe`。请在工作负载实际运行的宿主机或容器中，
以同一个用户执行探测。内核需要启用 Landlock LSM，并允许相关系统调用。
探测需要一个可写的临时目录，设置 `TMPDIR` 时使用该目录。无需 root 或 daemon。

探测和 best-effort 启动支持 Landlock ABI 1 及以上，严格模式的策略预检和启动要求 ABI 3
及以上。CLI 支持选用截至 ABI 5 的文件系统权限，运行时向当前内核查询 ABI。

## 探测宿主机或容器的 Landlock

```bash
agent-sec-cli landlock --probe
```

探测无需策略文件或目标程序。它在工作线程中安装测试规则集，确认已授权路径上的操作成功，
未授权路径上的操作返回 `EACCES`。标准输出只有一条 JSON 记录。退出码 `0` 表示安装、
适用的行为测试和清理都成功。探测失败返回 `1`。

| 字段 | 含义 |
| --- | --- |
| `version`、`operation` | 报告格式版本和操作名称 `probe`。 |
| `kernel_abi` | 当前内核返回的 ABI，查询失败时为 `null`。 |
| `installation` | `installed` 表示内核已应用规则集。安装前失败时为 `not_attempted`，准备或应用规则集失败时为 `failed`。 |
| `handled_access` | 已安装到测试规则集中的权限。规则集默认拒绝这些操作，并按路径规则授权。 |
| `verified_access` | 实际通过允许和拒绝测试的操作。探测读取（`read_file`）、写入（`write_file`）、新建普通文件（`make_reg`）、文件删除（`remove_file`，包括验证可写目录内仍可禁删），以及内核支持时的截断（`truncate`）。 |
| `skipped_access` | 当前 ABI 缺少的探测能力。ABI 1 和 2 会列出 `truncate`。 |
| `allowed_read`、`blocked_read_errno` | `true` 和 `13` 表示授权文件读到了预期内容，另一个文件返回 `EACCES`。 |
| `error` | 成功时为 `null`。失败报告 `stage`、`message`，以及可获取的 `errno`。操作失败时通过 `access` 标识权限，清理失败时包含 `fixture_path`。 |
| `cleanup_error` | 主要错误发生后，清理也失败时出现。包含清理错误和 `fixture_path`，可据此定位残留的测试文件。 |

例如，`handled_access` 中的 `execute` 表示探测装上了执行权限控制。实际做过的行为测试见
`verified_access`。

### 文件系统权限

| 权限 | 首次支持的 ABI | Landlock 可以允许或拒绝的操作 |
| --- | --- | --- |
| `execute` | 1 | 将文件作为程序执行。 |
| `read_file` | 1 | 以读取方式打开文件。 |
| `read_dir` | 1 | 打开目录以读取或列出目录项。 |
| `write_file` | 1 | 以写入方式打开文件。规则集接管 `truncate` 后，带 `O_TRUNC` 打开文件还会检查截断权限。 |
| `truncate` | 3 | 修改文件长度，或用 `O_TRUNC` 清空文件。 |
| `remove_dir` | 1 | 删除空目录，或在重命名时移除目录的旧名称。 |
| `remove_file` | 1 | 删除文件目录项，或在重命名时移除旧名称。 |
| `make_char` | 1 | 添加字符设备节点。 |
| `make_dir` | 1 | 添加子目录。 |
| `make_reg` | 1 | 添加普通文件。 |
| `make_sock` | 1 | 添加有文件系统路径的 Unix 域套接字。 |
| `make_fifo` | 1 | 添加命名管道。 |
| `make_block` | 1 | 添加块设备节点。 |
| `make_sym` | 1 | 添加符号链接。 |
| `refer` | 2 | 跨目录移动条目或创建硬链接，还需满足源和目标的其他权限。 |
| `ioctl_dev` | 5 | 对字符设备和块设备发起设备专用的 `ioctl` 操作。 |

对应对象类型支持重命名或硬链接时，`make_*` 权限也控制能否添加目标目录项。详见
[Linux 文件系统权限](https://docs.kernel.org/6.6/userspace-api/landlock.html#filesystem-flags)和
[设备 ioctl 支持](https://docs.kernel.org/6.10/userspace-api/landlock.html#ioctl-support)。

## 启动前预检 Cedar 策略

在 `policy.cedar` 所在目录执行以下命令，把实际要启动的程序放在 `--` 后。示例使用
`/bin/true`。

```bash
agent-sec-cli landlock --check --policy policy.cedar -- /bin/true
agent-sec-cli landlock --check --best-effort --policy policy.cedar -- /bin/true
```

`--policy` 也接受以单个参数传入的内联 Cedar 文本或 Cedar 源封装。以下命令预检一条
允许读取整个文件系统的策略。

```bash
agent-sec-cli landlock --check --policy 'permit(principal, action == SecCore::Action::"file.read", resource);' -- /bin/true
```

策略较长或需要避免在进程参数中暴露策略内容时，请使用文件。文件名形似内联策略时，
可在文件名前加 `./`。

`--check` 演练规则映射和内核安装，不启动目标。JSON 的 `projected` 列出拟授予的路径权限，
`diagnostics` 记录规则映射结果。退出码 `0` 表示预检安装成功。拒绝时返回 `1`，并报告
`error.stage`。依赖 best-effort 结果前，请检查诊断信息。
去掉 `--check` 即可运行目标。由上层程序监督启动时，可以通过 `--status-fd FD`
把逐行 JSON 报告写入继承的管道。读取到 EOF，可收到随后发生的 exec 失败。

如果授权路径经过符号链接（例如部分系统上的 `/bin`），严格模式会拒绝该策略。
`--best-effort` 会跳过该授权，不跟随链接，并记录 `skipped_grant` 诊断信息，继续安装其余规则。
该模式也会跳过不支持的字符设备（例如 `/dev/urandom`），仍支持对 `/dev/null` 的授权。
如果没有剩余授权，受管权限仍默认拒绝。即使规则安装成功，目标程序也可能无法运行。
如需授权访问链接指向的目录，请使用真实目录路径。

### 执行规则

用静态 Cedar `file.exec` 规则授权具体的可执行文件路径或目录树。策略应包含目标程序和
所需的可执行文件，包括适用的解释器。规则覆盖目标及其子进程。具备读取权限时，已获授权的
解释器可以把脚本当作输入读取。

授权目录树时，在同一条规则中同时匹配目录本身和它的子路径，例如
`resource.path == "/usr" || resource.path like "/usr/*"`。
`agent-sec-cli policy default` 输出的策略对 `/bin`、`/usr`、`/lib` 和 `/lib64`
使用这种写法，不授予 `/tmp` 下的程序执行权限。默认策略还包含 Landlock 无法完整实施的
读取限制，例如匹配私钥路径的规则。使用 `--best-effort` 时，请先检查诊断信息再运行程序。

参数和工作目录谓词需要运行时授权。严格模式会拒绝无法映射的适用执行规则。
`--best-effort` 继续由 Landlock 管控执行，并撤去无法映射的执行授权。如果无法映射的是
执行限制，则撤去全部执行授权。没有适用执行规则的策略保留工作负载原有的执行权限。

### 启动失败排查

如果目标程序缺少生效的 `file.exec` 授权，启动器会显示路径，并建议改用已授权的程序。
若 Cedar 的 `forbid` 明确禁止执行该程序，可以用 `@message` 补充原因。
在 `/usr/bin/true` 是普通可执行文件的主机上运行以下示例。

```bash
agent-sec-cli landlock --policy '@message("Use the approved tool.") forbid(principal, action == SecCore::Action::"file.exec", resource is SecCore::File) when { resource.path == "/usr/bin/true" };' -- /usr/bin/true
```

```text
agent-sec-cli: [Landlock] Cannot execute /usr/bin/true: Permission denied (os error 13). Cedar explicitly forbids file.exec. Use the approved tool.
```

若目标已有执行授权，请检查解释器和文件权限。若策略应用失败，请检查授权路径是否存在。
已有 JSON 报告的 `error.message` 也会显示相同提示。Sandbox 在 `required` 模式下
需要内核启用 Landlock 且 ABI 至少为 3。如果 Cosh 继承的 Landlock 规则层数已达上限，
Shell 工具会在命令执行前返回以下提示。

```text
Blocked by hook: [Landlock] Sandbox startup blocked: ruleset layer limit reached. Reduce nested Landlock sessions.
```

请减少外层 Landlock 启动器的嵌套次数，再重新启动 Cosh。这些提示只覆盖启动阶段。
