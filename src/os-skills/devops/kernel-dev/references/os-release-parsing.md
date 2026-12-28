# os-release 字段解析

`packages.sh` 的 `read_os_release_field` 在读取值后会先去掉 `=` 两侧的空白，再剥离可选的外层单引号或双引号。`trim_os_release_value` 同时供 `normalize_alinux_identity_value` 使用，保证身份判断和显示名称得到相同的规范化结果。

## 处理顺序

1. 去掉行首空白，跳过空行和注释。
2. 按第一个 `=` 分割键和值。
3. 去掉值首尾空白，再剥离成对的外层引号。
4. 拒绝空值或仅含空白的值。

## 回归测试

- `src/os-skills/tests/test_kernel_dev_os_release_whitespace.py` 覆盖 `NAME= Alinux4`、`PRETTY_NAME= "Alinux4"`、单引号、尾随空白、空值和身份判断。
- `src/os-skills/tests/test_kernel_dev_os_release_and_eof.py` 覆盖 `read_alinux_os_name` 的空白处理。
