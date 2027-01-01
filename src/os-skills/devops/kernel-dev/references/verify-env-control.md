# verify-env.sh、setup.sh、check-env.sh 与 install-deps.sh 构建目录路径校验

`verify-env.sh`、`setup.sh`、`check-env.sh` 和 `install-deps.sh` 在打印或检查 `KERNEL_BUILD_DIR` 之前，会拒绝包含任何控制字符的路径。`verify-env.sh`、`setup.sh` 和 `check-env.sh` 在构建目录是符号链接时，还会对解析出的真实目标路径做同样的检查，避免目标名里的换行或控制字符被打印成额外的状态行。`contains_control_char` 定义在 `scripts/packages.sh` 中，由四个脚本共用；它在 `LC_ALL=C` 下按字节检查，拒绝 C0 控制字符（U+0001-U+001F）、DEL（U+007F）、UTF-8 C1 控制字符（U+0080-U+009F，即 `C2 80`-`C2 9F`）、原始单字节 `0x80`-`0x9F` 以及非法 UTF-8；合法的多字节 UTF-8 路径仍然允许。

## 检查顺序

`verify-env.sh`：

1. 运行内核版本无效时报告构建目录不可用。
2. 路径包含控制字符时报告 `Build directory path must not contain newlines or control characters`，不再继续检查目录或调用 `make`。
3. 构建目录存在时用 `cd -P` 解析物理路径。路径中的 `..` 指向符号链接目标的上级目录。目标路径包含控制字符（包括末尾换行）时以同一条消息失败，不打印该路径，也不调用 `make`。
4. Step 4 检查 Makefile 和 Module.symvers，Step 8 使用同一物理路径试编译，避免检查和编译落在不同的构建树。

`setup.sh`：

1. 运行内核版本无效时在 `require_kernel_release` 中直接退出。
2. 路径包含控制字符时向 stderr 报告 `Kernel build directory path must not contain newlines or control characters` 并以状态 1 退出，不再检查目录或打印路径。
3. 构建目录可用时先用 `readlink -f` 解析符号链接目标，目标路径包含控制字符时向 stderr 报告同一条消息并以状态 1 退出，不再打印解析后的路径，也不输出 `Setup Complete`。
4. 其余情况继续检查目录、Makefile、gcc、make 和 kmod。

`check-env.sh`：

1. 路径包含控制字符时报告 `Kernel build directory path must not contain newlines or control characters`，将构建目录标记为缺失，不再探测目录，也不在摘要中打印原始路径。
2. 构建目录可用时先用 `readlink -f` 解析符号链接目标，目标路径包含控制字符时报告同一条消息，将构建目录标记为缺失且无效，摘要输出 `the kernel build directory path (contains control characters)`，不再打印解析后的路径。
3. 其余情况继续检查目录和 Makefile；摘要只对通过校验的路径输出 `the build directory ...`。

`install-deps.sh`：

1. 先校验 `BUILD_DIR`（在 `update_package_index` 和软件包安装之前）：路径包含控制字符时报告 `Kernel build directory path must not contain newlines or control characters`，打印 `Installation Incomplete` 摘要并以非 0 退出；该分支不会调用包管理器，不会打印 `Using KERNEL_BUILD_DIR override`，失败摘要也不输出原始路径。
2. 其余情况先更新包索引并安装软件包；安装完成后再打印 override 提示（仅当 `KERNEL_BUILD_DIR` 非空），并检查目录和 Makefile；`KERNEL_BUILD_DIR` 未设置时仍检查 `/lib/modules/$KERNEL_VER/build`。
3. 所有诊断都用 `printf '%s'` 输出路径，因此字面反斜杠转义（例如 `\033[31m`）按原样显示，不会被解释成终端控制序列。

## 回归测试

- `src/os-skills/tests/test_kernel_dev_verify_env.py` 覆盖换行路径拒绝。
- `src/os-skills/tests/test_kernel_dev_verify_env_control.py` 覆盖回车、ESC、制表符、UTF-8 C1、原始 C1 字节、非法 UTF-8、合法 UTF-8、缺失路径、符号链接目标含换行时拒绝并跳过 `make`，以及不调用 `make`。
- `src/os-skills/tests/test_kernel_dev_setup.py` 覆盖换行、UTF-8 C1、原始 C1 字节和非法 UTF-8 的 `KERNEL_BUILD_DIR` 拒绝，以及符号链接目标含换行时拒绝并停止 setup（`test_symlink_target_with_newline_is_rejected`）。
- `src/os-skills/tests/test_kernel_dev_check_env.py` 在 `LC_ALL=C` 下覆盖换行、UTF-8 C1、原始 C1 字节、非法 UTF-8 的拒绝，以及合法 UTF-8 路径继续通过；符号链接目标含换行时拒绝并将构建目录标记为无效（`test_symlink_target_with_newline_is_rejected`）。
- `src/os-skills/tests/test_kernel_dev_install_deps.py` 覆盖 `KERNEL_BUILD_DIR` 的自定义目录、缺失 Makefile、换行、字面反斜杠转义（`\033[31m`）和原始 C1 字节的拒绝，且拒绝时不打印 override 提示或原始路径；`test_control_char_build_dir_is_rejected_before_install` 与 `test_raw_c1_build_dir_is_rejected_before_install` 断言含控制字符的路径在调用包管理器之前就退出。
- `src/os-skills/tests/test_kernel_dev_build_dir_override.py` 覆盖 `KERNEL_BUILD_DIR` 的符号链接目录、断链、普通文件和空值。
