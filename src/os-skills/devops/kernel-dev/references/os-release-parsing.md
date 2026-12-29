# os-release 字段解析

`packages.sh` 的 `read_os_release_field` 在读取值后会先去掉 `=` 两侧的空白，再剥离可选的外层单引号或双引号。`parse_os_release_value` 负责这次规范化与校验，`read_os_release_field` 和 `normalize_alinux_identity_value` 共用它，保证身份判断和显示名称得到相同的处理结果。

## 处理顺序

1. 去掉行首空白，跳过空行和注释。
2. 按第一个 `=` 分割键和值。
3. 去掉值首尾空白。
4. 值中出现除制表符外的 C0/DEL/C1 控制字符、原始控制字节或非法 UTF-8 时拒绝该值（`ID_LIKE` 用制表符分隔 ID，因此制表符保留）。
5. 成对的外层引号会被剥离；未闭合的引号、不成对的引号、未加引号值中的任何引号，以及剥离外层引号后仍然残留的同类型引号都会被拒绝。
6. 拒绝空值或仅含空白的值。

任一校验失败时，`read_os_release_field` 返回非 0，`read_alinux_os_name` 依次回退到 `NAME` 和 `Alinux4`；`normalize_alinux_identity_value` 返回空值，使该字段不再作为 Alinux 身份标记。

## 回归测试

- `src/os-skills/tests/test_kernel_dev_os_release_whitespace.py` 覆盖 `NAME= Alinux4`、`PRETTY_NAME= "Alinux4"`、单引号、尾随空白、空值和身份判断。
- `src/os-skills/tests/test_kernel_dev_os_release_and_eof.py` 覆盖 `read_alinux_os_name` 的空白处理。
- `src/os-skills/tests/test_kernel_dev_os_release_quotes.py` 覆盖未闭合引号、孤立尾引号、剥离外层引号后残留的同类型引号、控制字节、带控制字符的身份值、制表符分隔的 `ID_LIKE`，以及合法的双引号、单引号、UTF-8 显示名称和跨类型引号（`'Alinux "4"'` 与 `"Bob's Linux"`）。
