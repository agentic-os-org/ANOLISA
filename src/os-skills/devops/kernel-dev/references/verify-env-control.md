# verify-env.sh、setup.sh 与 check-env.sh 构建目录路径校验

`verify-env.sh`、`setup.sh` 和 `check-env.sh` 在打印或检查 `KERNEL_BUILD_DIR` 之前，会拒绝包含任何控制字符的路径。`contains_control_char` 定义在 `scripts/packages.sh` 中，由三个脚本共用；它在 `LC_ALL=C` 下按字节检查，拒绝 C0 控制字符（U+0001-U+001F）、DEL（U+007F）、UTF-8 C1 控制字符（U+0080-U+009F，即 `C2 80`-`C2 9F`）、原始单字节 `0x80`-`0x9F` 以及非法 UTF-8；合法的多字节 UTF-8 路径仍然允许。

## 检查顺序

`verify-env.sh`：

1. 运行内核版本无效时报告构建目录不可用。
2. 路径包含控制字符时报告 `Build directory path must not contain newlines or control characters`，不再继续检查目录或调用 `make`。
3. 其余情况继续检查目录、Makefile 和 Module.symvers。

`setup.sh`：

1. 运行内核版本无效时在 `require_kernel_release` 中直接退出。
2. 路径包含控制字符时向 stderr 报告 `Kernel build directory path must not contain newlines or control characters` 并以状态 1 退出，不再检查目录或打印路径。
3. 其余情况继续检查目录、Makefile、gcc、make 和 kmod。

`check-env.sh`：

1. 路径包含控制字符时报告 `Kernel build directory path must not contain newlines or control characters`，将构建目录标记为缺失，不再探测目录，也不在摘要中打印原始路径。
2. 其余情况继续检查目录和 Makefile；摘要只对通过校验的路径输出 `the build directory ...`。

## 回归测试

- `src/os-skills/tests/test_kernel_dev_verify_env.py` 覆盖换行路径拒绝。
- `src/os-skills/tests/test_kernel_dev_verify_env_control.py` 覆盖回车、ESC、制表符、UTF-8 C1、原始 C1 字节、非法 UTF-8、合法 UTF-8、缺失路径以及不调用 `make`。
- `src/os-skills/tests/test_kernel_dev_setup.py` 覆盖换行、UTF-8 C1、原始 C1 字节和非法 UTF-8 的 `KERNEL_BUILD_DIR` 拒绝。
- `src/os-skills/tests/test_kernel_dev_check_env.py` 在 `LC_ALL=C` 下覆盖换行、UTF-8 C1、原始 C1 字节、非法 UTF-8 的拒绝，以及合法 UTF-8 路径继续通过。
