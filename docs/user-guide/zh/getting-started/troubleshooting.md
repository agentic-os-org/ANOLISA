# 故障排查

使用 ANOLISA 组件时的常见问题和解决方案。

---

## 诊断工具

ANOLISA 提供内置诊断命令，帮助识别和解决问题。

### anolisa doctor

对所有已安装组件运行全面健康检查：

```bash
anolisa doctor
```

检查项包括：
- 组件二进制文件可用性
- 配置文件有效性
- 运行时依赖（FUSE、btrfs、eBPF）
- 适配器连接性
- 权限问题

### anolisa bug

生成诊断报告，用于提交 Bug：

```bash
anolisa bug
```

该命令将 Markdown 报告打印到终端，默认不会创建报告文件。若要保存纯
Markdown 以便分享前检查，可运行：

```bash
anolisa --quiet bug > anolisa-bug-report.md
```

### anolisa logs

查看组件日志：

```bash
# 查看特定组件日志
anolisa logs <component>

# 查看 warning 和 error 记录（--level 是 --severity 的别名）
anolisa logs <component> --severity warn

# 显示最后 N 行
anolisa logs <component> --limit 50
```

---

## 常见问题

### 权限错误

**现象**：运行 `anolisa install` 时提示 `Permission denied`

**原因**：部分组件需要 system mode（root 权限）。

**解决**：

```bash
# system-mode 组件（agentsight、agent-sec-core）
sudo anolisa install <component>

# user-mode 组件，确保 ~/.local/bin 可写
ls -la ~/.local/bin/
```

---

**现象**：访问 `/dev/fuse` 时提示 `Permission denied`

**原因**：用户不在 `fuse` 组或设备不可用。

**解决**：

```bash
# 将用户添加到 fuse 组
sudo usermod -aG fuse $USER

# 验证设备存在
ls -la /dev/fuse
```

---

### 组件安装失败

**现象**：`anolisa install tokenless` 因网络错误失败

**解决**：

```bash
# 查看检测到的运行环境
anolisa env

# 使用 verbose 模式重试
anolisa --verbose install tokenless

# 替代方式：使用 YUM
sudo yum install anolisa tokenless
sudo anolisa --install-mode system adopt tokenless
```

---

**现象**：源码编译时 `cargo build` 失败

**解决**：

```bash
# 确认 Rust 工具链已安装
rustup show

# 更新到最新 stable
rustup update stable

# 查看检测到的构建环境
anolisa env
```

---

### 适配器问题

**现象**：Tokenless hook 在 cosh 中未激活

**解决**：

```bash
# 验证 hook 安装
ls ~/.config/cosh/hooks/

# 重新安装 hook
/usr/share/tokenless/scripts/install.sh --cosh

# 检查 cosh hook 配置
cat ~/.config/cosh/config.toml | grep -A5 hooks
```

---

**现象**：ws-ckpt 插件未被 OpenClaw 检测到

**解决**：

```bash
# 重新安装插件
ws-ckpt plugin install --runtime openclaw

# 在实际 Agent 用户及相同的 profile、状态目录下验证插件注册
openclaw plugins list --json
```

检查列表中是否有 `ws-ckpt`。默认插件目录为 `~/.openclaw/extensions/ws-ckpt`；
使用自定义 `OPENCLAW_STATE_DIR` 时，以该目录下的 `extensions/ws-ckpt` 为准。
组件已安装不代表框架插件已注册，详细步骤见[插件安装](../ws-ckpt/framework-integration.md#插件安装)。

---

### ws-ckpt 问题

**现象**：`ws-ckpt checkpoint` 失败，提示 "not a btrfs filesystem"

**解决**：

```bash
# 检查文件系统类型
df -T /path/to/workspace
ws-ckpt config
```

打开输出中 `Config file` 指向的文件（通常是 `/etc/ws-ckpt/config.toml`）：

```bash
sudoedit /etc/ws-ckpt/config.toml
```

如果是全新安装，且 `btrfs_mount` 指向无效挂载点，删除该配置项，将 `[backend]` 的
`type` 设为 `"auto"`，再运行 `sudo systemctl restart ws-ckpt`。已有安装请先查看
[存储后端选择](../ws-ckpt/configuration.md#存储后端选择)，避免更改后无法访问已有快照。

---

**现象**："workspace path must not be Agent startup directory"

**原因**：ws-ckpt 工作区设为 Agent 的 CWD 或其父目录。

**解决**：在原目标目录之外启动 Agent，将插件的默认工作区改为专用项目目录。
OpenClaw 中请 Agent 使用 `ws-ckpt-config` 工具更新 `workspace`，例如说
「请把默认工作区设为 `/home/user/projects/my-project`」。Hermes 可使用：

```bash
hermes config set plugins.ws-ckpt.workspace /home/user/projects/my-project
```

`ws-ckpt config` 只配置 daemon 和工作区保留策略，不提供 `config set workspace.path`。
配置后应确认工作区已就绪，见[插件配置](../ws-ckpt/framework-integration.md#插件配置)。

---

**现象**：`ws-ckpt checkpoint` 或 `init` 失败，提示 "workspace root is an active
mount point"，旧版本上表现为 "failed to rename original directory to backup:
Device or resource busy (os error 16)"

**原因**：初始化工作区要把原目录改名后作为备份，而 `rename(2)` 对「自身是挂载点」的
目录会返回 `EBUSY`。最常见的触发方式是先用 in-place 模式挂载了 SkillFS，再对同一路径
打快照。

**解决**：先确认该路径是不是挂载点，卸载后重试：

```bash
# 确认是否为挂载点
findmnt --mountpoint /path/to/workspace

# in-place SkillFS 挂载
skillfs stop /path/to/workspace

# 其他 FUSE 挂载
fusermount3 -u /path/to/workspace

ws-ckpt checkpoint -w /path/to/workspace -s my-snapshot
```

被拒绝的只有工作区根目录本身。工作区内部的嵌套挂载不会阻止 `init`，但挂载会留在初始化
时改名移走的备份目录上，新工作区里只有其内容的普通副本 —— 初始化前先卸载嵌套挂载，或让
挂载点保持在工作区目录树之外。工作区初始化完成后再挂载 SkillFS 不影响后续快照。

---

### SkillFS 问题

**现象**：`skillfs mount` 失败，提示 "FUSE not available"

**解决**：

```bash
# 安装 FUSE3
sudo yum install fuse3 fuse3-devel

# 加载 FUSE 内核模块
sudo modprobe fuse

# 验证
ls /dev/fuse
```

---

### AgentSight 问题

**现象**：AgentSight 无 eBPF 数据

**原因**：内核能力不足或不支持 eBPF。

**解决**：

```bash
# 检查内核版本（建议 >= 5.4）
uname -r

# 查看内核能力，再诊断已安装的组件
anolisa env
sudo anolisa --install-mode system doctor agentsight

# AgentSight 需要 system mode
sudo anolisa install agentsight
```

---

## 获取帮助

如果以上步骤未能解决问题：

1. 运行 `anolisa bug` 并附上报告
2. 查看组件日志：`anolisa logs <component>`
3. 在 ANOLISA GitHub 仓库提交 Issue
