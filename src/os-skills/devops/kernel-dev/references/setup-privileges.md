# setup.sh 权限检查与 sudo 可用性

`setup.sh` 在 Step 3（Privilege Check）决定后续软件包安装是否需要 `sudo`。当前用户不是 root 时，脚本会先确认 PATH 中存在 `sudo`，再提示输入密码；如果 `sudo` 不可用，脚本会在 Step 4 安装软件包之前失败，而不是先打印密码提示、再在安装阶段被重定向隐藏错误。

## 检查顺序

1. 当前用户是 root（`EUID == 0`）：打印 `Running as root`，清空 `SUDO_CMD`，后续直接调用包管理器。
2. 当前用户不是 root：打印 `Root privileges required for package installation`，然后调用 `require_sudo`。
3. `require_sudo` 使用 `command -v sudo` 检查 `sudo` 是否存在：
   - 不存在：向 stderr 打印 `✗ sudo not found` 和 `Run this script as root, or install sudo and re-run.`，返回 1；Step 3 以状态 1 退出，不进入 Step 4，也不会调用包管理器。
   - 存在：打印 `Please enter your sudo password when prompted.`，设置 `SUDO_CMD="sudo"`，继续原有的安装流程。

## 失败时的输出

非 root 且 PATH 中没有 `sudo` 时，stdout 保留 Step 3 的权限提示，stderr 给出明确原因和下一步：

```text
  ⚠ Root privileges required for package installation
  ✗ sudo not found
  Run this script as root, or install sudo and re-run.
```

此时不会打印 `Please enter your sudo password when prompted.`，不会打印 `Installing common packages...`，也不会调用包管理器（测试中不会生成 `pkg.log`）。

## 回归测试

- `src/os-skills/tests/test_kernel_dev_setup.py` 的 `build_env` 支持 `with_sudo`；`run_setup` 支持 `with_sudo` 与 `simulate_root`（后者通过 `redirected_script` 替换 `EUID` 判断），用于控制 mock PATH 中是否包含 `sudo` 以及是否走 root 分支。
- `src/os-skills/tests/test_kernel_dev_setup_sudo.py` 覆盖：
  - 非 root 且无 `sudo`：退出码 1，stderr 包含 `sudo not found` 与修复提示，stdout 不包含密码提示和 Step 4 输出，包管理器与 `sudo` 均未运行。
  - 非 root 且有 `sudo`：保留密码提示，通过 `sudo` 调用包管理器（测试断言 `sudo.log` 与 `pkg.log`），正常安装并打印 `Setup Complete!`。
  - root 分支：不需要 `sudo`，直接调用包管理器并完成安装（测试断言未生成 `sudo.log`）。
