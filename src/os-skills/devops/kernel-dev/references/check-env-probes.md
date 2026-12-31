# check-env.sh 的 uname 探测校验

`check-env.sh` 在查询软件包和构建目录之前会执行 `uname -m` 与 `uname -r`，并在探测失败或输出非法时立即报错退出：

- `uname -m` 退出非 0 时输出 `Error: failed to detect host architecture (uname -m failed).` 并退出 1。
- `uname -m` 输出去掉一个正常行尾换行和可选尾部 CR 后必须是单行 `[A-Za-z0-9._-]+` 标记；空值、额外尾部空行、内部多行、空白或控制字符会输出 `Error: invalid host architecture from uname -m: ...`（用 `%q` 转义）并退出 1。
- `uname -r` 退出非 0 时输出 `Error: failed to detect running kernel version (uname -r failed).` 并退出 1。
- `uname -r` 输出去掉一个正常行尾换行和可选尾部 CR 后必须满足与 `packages.sh` 中 `is_valid_kernel_ver` 相同的规则（非空、不是 `.`/`..`、不以 `-` 开头、只含 `[A-Za-z0-9._+-]`）；非法输出会输出 `Error: invalid running kernel version from uname -r: ...`（用 `%q` 转义）并退出 1。
- 合法的 `x86_64`、`aarch64` 及其他单行标记继续通过；非 Alinux 或非 x86_64/aarch64 架构仍按原有流程报告。探测失败时不会再打印 `All dependencies are installed!`，也不会继续查询软件包。
- Bash 命令替换无法保留 NUL 字节，探测输出中的 NUL 会被忽略。
