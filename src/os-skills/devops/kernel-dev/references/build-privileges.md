# build-kernel.sh 权限检查

`build-kernel.sh` 在打印构建横幅之后、`detect_system` 之前调用 `check_root`，
决定后续安装与写入步骤是否需要 `sudo`。

## 检查顺序

1. 当前用户是 root（`EUID == 0`）：清空 `SUDO_CMD`，后续直接执行安装命令。
2. 当前用户不是 root：先用 `command -v sudo` 确认 `sudo` 在 PATH 中。
   - 不存在：输出 `✗ Root privileges are required for installation, but sudo is not available in PATH`
     与 `✗ Run this script as root, or install sudo and re-run.`，以状态 1 退出；
     不会进入 `detect_system`，也不会调用任何包管理器或 grub 命令。
   - 存在：打印 `Root privileges recommended for full functionality`，设置 `SUDO_CMD="sudo"`，继续原有流程。

## 回归测试

`src/os-skills/tests/test_kernel_dev_build_sudo.py` 把 EUID 判断替换为始终为真的分支，
并在不含 `sudo` 的 PATH 中运行 `build-kernel.sh status`，断言退出码非 0 且输出包含
`sudo is not available` 与修复提示。
