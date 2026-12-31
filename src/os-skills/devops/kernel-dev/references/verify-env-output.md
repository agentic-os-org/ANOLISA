# verify-env.sh 输出约定

`verify-env.sh` 的检查结果统一通过 `check_pass`、`check_fail`、`check_warn` 输出。这些函数只把颜色变量交给 `printf '%b'` 解释，路径和工具版本等消息内容一律用 `printf '%s'` 原样打印。

## 为什么不用 echo -e

`echo -e` 会解释消息里的反斜杠转义。`KERNEL_BUILD_DIR` 中的字面 `\n`、`\t`、`\033[31m`，以及 GCC、Make、kmod 版本行里的 `\c`，都会变成换行、制表符、终端控制序列或吞掉行尾换行，导致状态行被拆分或粘连。

## 回归测试

- `src/os-skills/tests/test_kernel_dev_verify_env.py` 覆盖检查辅助函数和构建目录路径。
- `src/os-skills/tests/test_kernel_dev_verify_env_escapes.py` 覆盖字面路径、缺失路径、GCC/Make/kmod 版本转义和步骤标题颜色。

修改输出格式时，保持颜色前缀仍然生效，并确保消息内容不经过转义解释。
