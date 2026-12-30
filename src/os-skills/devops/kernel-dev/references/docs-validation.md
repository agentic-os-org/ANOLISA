# 参考文档校验

`scripts/validate-docs.py` 校验 `docs/` 下的 `troubleshooting.md`、`module-signing.md` 和 `build-performance.md`。校验前会拒绝符号链接或 Windows NTFS 目录联接（junction）的 `docs/` 目录或文档文件，避免读取 skill 目录之外的内容；缺失文件、不可读文件和非法 UTF-8 仍按原错误报告。目录联接的检测优先使用 Python 3.12+ 的 `Path.is_junction()`，旧版本在 Windows 上回退到 `lstat` 的 `st_reparse_tag == IO_REPARSE_TAG_MOUNT_POINT`。

标准输出写入失败（例如管道断开）时，脚本向 stderr 输出 `error: cannot write kernel-dev docs validation result: ...` 并以状态 `1` 退出，不再在解释器退出时抛出 `BrokenPipeError` / `Exception ignored`；fd 1 在启动后被关闭时同样只报告一次该诊断并以状态 `1` 退出，不会二次关闭 fd 1 导致退出码 `120`。

## 路径检查顺序

`check_docs_dir` 先用 `lstat` 判断 `docs/` 本身，再检查目录是否可读可进入：

1. 路径不存在：报告 `docs directory: missing`。
2. `lstat` 因权限等原因失败：报告 `docs directory: cannot access directory: <原因>`。
3. 路径是符号链接或目录联接（包括悬空链接）：报告 `docs directory: symlink not allowed`。
4. 路径不是目录：报告 `docs directory: not a directory`。
5. 目录缺少读或执行权限（`os.access(docs_dir, os.R_OK | os.X_OK)` 为假）：报告 `docs directory: not readable`。

`check_document` 对每个文档先用 `lstat` 判断路径类型，再读取内容：

1. 路径不存在：报告 `<name>: missing file`。
2. `lstat` 因权限等原因失败：报告 `<name>: cannot access file: <原因>`。
3. 路径是符号链接或目录联接（包括悬空链接）：报告 `<name>: symlink not allowed`。
4. 路径不是普通文件（例如目录）：报告 `<name>: not a regular file`。
5. 读取失败：非法 UTF-8 报告 `<name>: cannot read file: invalid UTF-8`，其他 `OSError` 报告 `<name>: cannot read file: <原因>`。

## 回归测试

- `src/os-skills/tests/test_kernel_dev_docs_commands.py` 覆盖禁用命令、必需命令、缺失文档、非法 UTF-8、不可读文档和退出码。
- `src/os-skills/tests/test_kernel_dev_validate_docs_symlink.py` 覆盖符号链接文档、符号链接目录、悬空符号链接、目录冒充文档、缺失目录和普通文件冒充目录。
- `src/os-skills/tests/test_kernel_dev_validate_docs_permissions.py` 覆盖不可读 `docs/` 目录、不可搜索目录、`lstat` 权限错误和不可访问文档路径。
- `src/os-skills/tests/test_kernel_dev_validate_docs_junction.py` 覆盖 NTFS 目录联接作为 `docs/` 目录或文档条目、`Path.is_junction()` 与 `lstat` 复解析标记的检测，以及模拟 junction 时的拒绝路径。
- `src/os-skills/tests/test_skill_cli_closed_stdout_remaining.py` 覆盖 `validate-docs.py`、anolisa-guide `setup_env.py` 和 install-openclaw `install_openclaw.py` 的 stdout 写入失败退出码。
