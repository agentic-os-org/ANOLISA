# verify-env.sh 构建目录路径校验

`verify-env.sh` 在打印或检查 `KERNEL_BUILD_DIR` 之前，会拒绝包含任何控制字符的路径。`contains_control_char` 使用 `[[:cntrl:]]` 匹配换行、回车、制表符、ESC 等字符，避免终端状态行被覆盖或注入控制序列。

## 检查顺序

1. 运行内核版本无效时报告构建目录不可用。
2. 路径包含控制字符时报告 `Build directory path must not contain newlines or control characters`，不再继续检查目录或调用 `make`。
3. 其余情况继续检查目录、Makefile 和 Module.symvers。

## 回归测试

- `src/os-skills/tests/test_kernel_dev_verify_env.py` 覆盖换行路径拒绝。
- `src/os-skills/tests/test_kernel_dev_verify_env_control.py` 覆盖回车、ESC、制表符、缺失路径以及不调用 `make`。
