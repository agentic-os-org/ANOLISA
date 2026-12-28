# 参考文档校验

`scripts/validate-docs.py` 校验 `docs/` 下的 `troubleshooting.md`、`module-signing.md` 和 `build-performance.md`。校验前会拒绝符号链接的 `docs/` 目录或文档文件，避免读取 skill 目录之外的内容；缺失文件、不可读文件和非法 UTF-8 仍按原错误报告。
